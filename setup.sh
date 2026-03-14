#!/usr/bin/env bash
# =============================================================================
#  setup_seagauge.sh
#  Configura rede (nmcli), venv Python, requirements.txt e serviços systemd
#  para os 3 monitores SeaGauge no Raspberry Pi.
#
#  Uso:
#    sudo bash setup_seagauge.sh          # instalação/reconfiguração completa
#    sudo bash setup_seagauge.sh --reip   # só atualiza IPs e reinicia serviços
# =============================================================================

set -euo pipefail

# ── Caminhos e nomes ──────────────────────────────────────────────────────────
BASE_DIR="/opt/agw"
VENV_DIR="${BASE_DIR}/venv"          # venv ÚNICO compartilhado pelas 3 instâncias
SCRIPT="seagauge_monitor.py"
REQ_FILE="requirements.txt"
SYSTEMD_DIR="/etc/systemd/system"
ETH_IFACE="eth0"
NM_CONN="seagauge-eth0"

# ── Cores ─────────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GRN='\033[0;32m'; YLW='\033[1;33m'; CYN='\033[0;36m'; NC='\033[0m'
info()  { echo -e "${CYN}[INFO]${NC}  $*"; }
ok()    { echo -e "${GRN}[ OK ]${NC}  $*"; }
warn()  { echo -e "${YLW}[WARN]${NC}  $*"; }
err()   { echo -e "${RED}[ERRO]${NC}  $*" >&2; exit 1; }
ask()   { echo -e "${YLW}  ▶${NC} $*"; }

[[ $EUID -ne 0 ]] && err "Execute com sudo: sudo bash $0"

REIP_ONLY=false
[[ "${1:-}" == "--reip" ]] && REIP_ONLY=true

# =============================================================================
#  Validadores de entrada
# =============================================================================
read_ip() {
    local prompt="$1" varname="$2" input
    while true; do
        ask "$prompt"
        read -rp "    → " input
        if [[ "$input" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then
            local valid=true
            IFS='.' read -ra octs <<< "$input"
            for o in "${octs[@]}"; do (( o > 255 )) && valid=false && break; done
            $valid && { printf -v "$varname" '%s' "$input"; return; }
        fi
        warn "IP inválido: '$input' — use o formato x.x.x.x"
    done
}

read_prefix() {
    local prompt="$1" varname="$2" input
    while true; do
        ask "$prompt"
        read -rp "    → " input
        if [[ "$input" =~ ^[0-9]+$ ]] && (( input >= 0 && input <= 32 )); then
            printf -v "$varname" '%s' "$input"; return
        fi
        warn "Prefixo inválido: '$input' — use 0–32"
    done
}

# =============================================================================
#  CABEÇALHO
# =============================================================================
echo ""
echo -e "${CYN}══════════════════════════════════════════════════════${NC}"
echo -e "${CYN}  SeaGauge Setup — Raspberry Pi / NetworkManager${NC}"
echo -e "${CYN}══════════════════════════════════════════════════════${NC}"
echo ""

# =============================================================================
#  PASSO 1 — Coleta de IPs e prefixos MQTT
# =============================================================================
echo -e "  ${CYN}[ Rede dos SeaGauges — interface ${ETH_IFACE} ]${NC}"
echo ""

read_ip  "IP do SeaGauge BB (bordo):"    IP_BB
read_ip  "IP do SeaGauge BE (boreste):"  IP_BE
read_ip  "IP do SeaGauge CT (centro):"   IP_CT
read_prefix "Prefixo de rede dos SeaGauges (ex: 28 para /28):" PREFIX_SGW

echo ""
echo -e "  ${CYN}[ IP local do Raspberry na ${ETH_IFACE} ]${NC}"
echo ""
read_ip     "IP local do Raspberry (ex: 192.168.10.254):" IP_LOCAL
read_prefix "Prefixo da rede local (ex: 24 para /24):"   PREFIX_LOCAL

echo ""
echo -e "  ${CYN}[ Prefixos MQTT ]${NC}"
echo ""
ask "Prefixo MQTT do BB [padrão: tbl144/agwbb]:"; read -rp "    → " PREFIX_BB; PREFIX_BB="${PREFIX_BB:-tbl144/agwbb}"
ask "Prefixo MQTT do BE [padrão: tbl144/agwbe]:"; read -rp "    → " PREFIX_BE; PREFIX_BE="${PREFIX_BE:-tbl144/agwbe}"
ask "Prefixo MQTT do CT [padrão: tbl144/agwct]:"; read -rp "    → " PREFIX_CT; PREFIX_CT="${PREFIX_CT:-tbl144/agwct}"

# Confirmação
echo ""
echo -e "${CYN}  ── Resumo ──────────────────────────────────────────${NC}"
echo "    SeaGauge BB : ${IP_BB}  →  MQTT: ${PREFIX_BB}"
echo "    SeaGauge BE : ${IP_BE}  →  MQTT: ${PREFIX_BE}"
echo "    SeaGauge CT : ${IP_CT}  →  MQTT: ${PREFIX_CT}"
echo "    eth0 SGW    : ${IP_BB}/${PREFIX_SGW}"
echo "    eth0 local  : ${IP_LOCAL}/${PREFIX_LOCAL}"
echo "    venv Python : ${VENV_DIR}"
echo -e "${CYN}  ────────────────────────────────────────────────────${NC}"
echo ""
ask "Confirma e prossegue? (S/n):"; read -rp "    → " CONF
[[ "${CONF,,}" == "n" ]] && { info "Cancelado."; exit 0; }

# =============================================================================
#  PASSO 2 — Configura eth0 via nmcli
# =============================================================================
configure_network() {
    info "Configurando ${ETH_IFACE} via nmcli (conexão: '${NM_CONN}')..."

    ACTIVE=$(nmcli -t -f NAME,DEVICE con show --active 2>/dev/null \
             | awk -F: -v iface="$ETH_IFACE" '$2==iface {print $1}' || true)
    if [[ -n "$ACTIVE" && "$ACTIVE" != "$NM_CONN" ]]; then
        info "Desativando conexão ativa '$ACTIVE'..."
        nmcli con down "$ACTIVE" 2>/dev/null || true
    fi

    if nmcli con show "$NM_CONN" &>/dev/null; then
        info "Removendo conexão existente '$NM_CONN'..."
        nmcli con delete "$NM_CONN"
    fi

    info "Criando conexão '$NM_CONN'..."
    nmcli con add \
        type ethernet \
        ifname "$ETH_IFACE" \
        con-name "$NM_CONN" \
        ipv4.method manual \
        ipv4.addresses "${IP_BB}/${PREFIX_SGW},${IP_LOCAL}/${PREFIX_LOCAL}" \
        ipv4.gateway "" \
        ipv4.dns "" \
        ipv6.method disabled \
        connection.autoconnect yes

    info "Ativando '${NM_CONN}'..."
    nmcli con up "$NM_CONN" || warn "nmcli con up retornou erro — tente: nmcli con up $NM_CONN"

    sleep 1
    ok "Rede configurada."
    ip addr show "$ETH_IFACE" 2>/dev/null | grep -E "inet |state " | awk '{print "    " $0}' || true
    echo ""
}

configure_network

# =============================================================================
#  Modo --reip — só IPs, sem reinstalar venv nem serviços
# =============================================================================
if $REIP_ONLY; then
    info "Modo --reip: atualizando IPs nos scripts Python..."
    declare -A UNIT_IPS=( [bb]="$IP_BB" [be]="$IP_BE" [ct]="$IP_CT" )
    declare -A UNIT_PFX=( [bb]="$PREFIX_BB" [be]="$PREFIX_BE" [ct]="$PREFIX_CT" )

    for name in bb be ct; do
        sp="${BASE_DIR}/agw${name}/${SCRIPT}"
        if [[ -f "$sp" ]]; then
            sed -i "s|^SEAGAUGE_IP\s*=.*|SEAGAUGE_IP    = \"${UNIT_IPS[$name]}\"|"  "$sp"
            sed -i "s|^MQTT_PREFIX\s*=.*|MQTT_PREFIX    = \"${UNIT_PFX[$name]}\"|"  "$sp"
            sed -i 's|^SEAGAUGE_URL\s*=.*|SEAGAUGE_URL   = f"http://{SEAGAUGE_IP}/status.xml"|' "$sp"
            ok "$sp  →  IP=${UNIT_IPS[$name]}"
        else
            warn "Não encontrado: $sp"
        fi
    done

    info "Reiniciando serviços..."
    for svc in seagauge-bb seagauge-be seagauge-ct; do
        if systemctl list-unit-files "$svc" &>/dev/null; then
            systemctl restart "$svc" && ok "Reiniciado: $svc" || warn "Falha: $svc"
        else
            warn "$svc não existe ainda — rode sem --reip primeiro"
        fi
    done

    echo ""; ok "Reconfiguração de IPs concluída."
    print_status; exit 0
fi

# =============================================================================
#  PASSO 3 — Cria requirements.txt compartilhado
# =============================================================================
create_requirements() {
    local req="${BASE_DIR}/${REQ_FILE}"
    info "Criando ${req}..."
    mkdir -p "$BASE_DIR"
    cat > "$req" << 'EOF'
# SeaGauge Monitor — dependências Python
# Gerado automaticamente pelo setup_seagauge.sh
#
# requests 2.32.x — busca status.xml do SeaGauge via HTTP
# Suporte oficial: Python 3.9+ | Inclui urllib3 2.x
requests==2.32.5

# paho-mqtt 2.1.x — publica dados no broker MQTT
# IMPORTANTE: versão 2.x mudou a API de callbacks vs 1.x
# O seagauge_monitor.py usa CallbackAPIVersion.VERSION1
# Não faça downgrade para 1.6.x — a API é incompatível
paho-mqtt==2.1.0
EOF
    ok "requirements.txt criado: ${req}"
}

create_requirements

# =============================================================================
#  PASSO 4 — Cria venv Python compartilhado em /opt/agw/venv
# =============================================================================
create_venv() {
    info "Verificando Python 3..."
    PYTHON=$(command -v python3 || true)
    [[ -z "$PYTHON" ]] && err "Python 3 não encontrado. Instale: sudo apt install python3 python3-venv"

    PY_VER=$("$PYTHON" -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
    info "Python encontrado: $PYTHON (versão $PY_VER)"

    # Verifica python3-venv
    if ! "$PYTHON" -m venv --help &>/dev/null; then
        info "Instalando python3-venv..."
        apt-get install -y python3-venv python3-pip || err "Falha ao instalar python3-venv"
    fi

    if [[ -d "$VENV_DIR" ]]; then
        info "venv já existe em ${VENV_DIR} — verificando pip..."
    else
        info "Criando venv em ${VENV_DIR}..."
        "$PYTHON" -m venv "$VENV_DIR"
        ok "venv criado: ${VENV_DIR}"
    fi

    info "Atualizando pip dentro do venv..."
    "${VENV_DIR}/bin/pip" install --upgrade pip --quiet

    info "Instalando dependências (${BASE_DIR}/${REQ_FILE})..."
    "${VENV_DIR}/bin/pip" install -r "${BASE_DIR}/${REQ_FILE}" --quiet

    ok "Dependências instaladas no venv:"
    "${VENV_DIR}/bin/pip" show requests paho-mqtt \
        | grep -E "^(Name|Version):" \
        | awk '{printf "    %s\n", $0}'
    echo ""
}

create_venv

# =============================================================================
#  PASSO 5 — Prepara diretórios e scripts Python
# =============================================================================
setup_script() {
    local name="$1" ip="$2" prefix="$3"
    local dir="${BASE_DIR}/agw${name}"

    mkdir -p "$dir"

    # Copia o requirements.txt para referência local também
    cp "${BASE_DIR}/${REQ_FILE}" "${dir}/${REQ_FILE}"

    if [[ ! -f "${dir}/${SCRIPT}" ]]; then
        warn "Script não encontrado em ${dir}/${SCRIPT}"
        ask "Caminho do ${SCRIPT} para copiar (Enter para pular):"
        read -rp "    → " SRC
        if [[ -n "$SRC" && -f "$SRC" ]]; then
            cp "$SRC" "${dir}/${SCRIPT}"
            ok "Copiado → ${dir}/${SCRIPT}"
        else
            warn "Script não copiado. O serviço vai falhar até o arquivo existir."
            touch "${dir}/${SCRIPT}"
        fi
    fi

    if [[ -s "${dir}/${SCRIPT}" ]]; then
        sed -i "s|^SEAGAUGE_IP\s*=.*|SEAGAUGE_IP    = \"${ip}\"|"       "${dir}/${SCRIPT}"
        sed -i "s|^MQTT_PREFIX\s*=.*|MQTT_PREFIX    = \"${prefix}\"|"   "${dir}/${SCRIPT}"
        sed -i 's|^SEAGAUGE_URL\s*=.*|SEAGAUGE_URL   = f"http://{SEAGAUGE_IP}/status.xml"|' \
            "${dir}/${SCRIPT}"
        ok "${dir}/${SCRIPT}  →  IP=${ip}  PREFIX=${prefix}"
    fi

    chmod +x "${dir}/${SCRIPT}"
}

info "Preparando scripts Python..."
setup_script "bb" "$IP_BB" "$PREFIX_BB"
setup_script "be" "$IP_BE" "$PREFIX_BE"
setup_script "ct" "$IP_CT" "$PREFIX_CT"

# =============================================================================
#  PASSO 6 — Cria unit files systemd (usando o python do venv)
# =============================================================================
create_service() {
    local name="$1" desc="$2"
    local dir="${BASE_DIR}/agw${name}"
    local svc="seagauge-${name}.service"
    local python="${VENV_DIR}/bin/python3"

    cat > "${SYSTEMD_DIR}/${svc}" << EOF
[Unit]
Description=SeaGauge Monitor - ${desc}
After=network-online.target mosquitto.service
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=${dir}
ExecStart=${python} ${dir}/${SCRIPT}
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

    ok "Unit criado: ${SYSTEMD_DIR}/${svc}  (python: ${python})"
}

info "Criando unit files systemd..."
create_service "bb" "Bordo   (${IP_BB} → ${PREFIX_BB})"
create_service "be" "Boreste (${IP_BE} → ${PREFIX_BE})"
create_service "ct" "Centro  (${IP_CT} → ${PREFIX_CT})"

# =============================================================================
#  PASSO 7 — Habilita e inicia serviços
# =============================================================================
info "Ativando serviços..."
systemctl daemon-reload

for svc in seagauge-bb seagauge-be seagauge-ct; do
    systemctl enable --now "$svc" \
        && ok "Habilitado e iniciado: $svc" \
        || warn "Problema ao iniciar $svc — veja: journalctl -u $svc -n 30"
done

# =============================================================================
#  RESUMO FINAL
# =============================================================================
print_status() {
    echo ""
    echo -e "${CYN}══════════════════════════════════════════════════════${NC}"
    echo -e "${CYN}  Concluído${NC}"
    echo -e "${CYN}══════════════════════════════════════════════════════${NC}"
    echo ""
    echo "  Estrutura criada:"
    echo "    ${VENV_DIR}/          ← venv compartilhado"
    echo "    ${BASE_DIR}/requirements.txt"
    for n in bb be ct; do
        echo "    ${BASE_DIR}/agw${n}/${SCRIPT}"
        echo "    ${BASE_DIR}/agw${n}/${REQ_FILE}   (cópia de referência)"
    done
    echo ""
    echo "  Interface ${ETH_IFACE}:"
    ip addr show "$ETH_IFACE" 2>/dev/null \
        | grep "inet " | awk '{print "    " $2}' || echo "    (sem IPs visíveis ainda)"
    echo ""
    echo "  Serviços:"
    for svc in seagauge-bb seagauge-be seagauge-ct; do
        st=$(systemctl is-active "$svc" 2>/dev/null || echo "unknown")
        if [[ "$st" == "active" ]]; then
            echo -e "    ${GRN}●${NC} ${svc}  —  ${st}"
        else
            echo -e "    ${RED}●${NC} ${svc}  —  ${st}"
        fi
    done
    echo ""
    echo "  Comandos úteis:"
    echo "    Logs em tempo real:  journalctl -u seagauge-bb -f"
    echo "                         journalctl -u seagauge-be -f"
    echo "                         journalctl -u seagauge-ct -f"
    echo "    Status geral:        systemctl status seagauge-bb seagauge-be seagauge-ct"
    echo "    Trocar IPs/subrede:  sudo bash $0 --reip"
    echo "    Ativar venv manual:  source ${VENV_DIR}/bin/activate"
    echo ""
}

print_status
