#!/usr/bin/env python3
"""
SeaGauge ENET Monitor — G2 / G3 / G4 + MQTT
============================================
Dependências (ver requirements.txt):
    requests==2.32.5
    paho-mqtt==2.1.0

Instalação:
    source /opt/agw/venv/bin/activate
    pip install -r requirements.txt
"""

import re
import json
import time
import math
import logging
import socket
import xml.etree.ElementTree as ET
from datetime import datetime, date, timedelta

import requests
from requests.adapters import HTTPAdapter

try:
    import paho.mqtt.client as mqtt
    # paho-mqtt 2.x exige CallbackAPIVersion — importa para uso no mqtt_connect()
    from paho.mqtt.enums import CallbackAPIVersion
    MQTT_AVAILABLE = True
except ImportError:
    MQTT_AVAILABLE = False
    print("[AVISO] paho-mqtt não instalado. Execute: pip install paho-mqtt==2.1.0")


# ════════════════════════════════════════════════════════════════════
#  CONFIGURAÇÃO — edite apenas este bloco em cada instância
# ════════════════════════════════════════════════════════════════════

SEAGAUGE_IP    = "10.128.5.90"
SEAGAUGE_URL   = f"http://{SEAGAUGE_IP}/status.xml"
INTERVALO      = 10           # segundos entre leituras

# Interface de saída para rede isolada dos equipamentos
# Equivalente a --interface eth1 do curl (Linux / CAP_NET_RAW ou root)
# Deixe em branco para usar a rota padrão do SO: ETH1_INTERFACE = ""
ETH1_INTERFACE = "eth1"

SALVAR_JSON = False           # snapshot → seagauge_latest.json
SALVAR_LOG  = False           # histórico → seagauge_history.jsonl

MQTT_ENABLE    = True
MQTT_BROKER    = "XX.XX.XX.XX" #IP BROKER
MQTT_PORT      = 1883
MQTT_USER      = ""
MQTT_PASSWORD  = "senha broker"
MQTT_PREFIX    = "seaguage/agw"   # único por instância — define o client_id também
MQTT_QOS       = 1
MQTT_RETAIN    = True
MQTT_TLS       = False
MQTT_KEEPALIVE = 60

ALERTA_VOLT_BAIXO   = 11.5    # V
ALERTA_VOLT_CRITICO = 11.0    # V
ALERTA_TANK_BAIXO   = 15.0    # %

# Mapeamento de instâncias NMEA 2000 → nomes legíveis
TANK_NAMES = {
    0: "Port_Aft", 1: "Stbd_Aft",
    2: "Day1",     3: "Day2",
    4: "Day3",     5: "Day4",
}
ENGINE_NAMES  = {0: "Port",      1: "Stbd",      2: "Center"}
BATTERY_NAMES = {0: "Battery_1", 1: "Battery_2", 2: "Battery_3", 3: "Battery_4"}
RUDDER_NAMES  = {0: "Port_Rudder", 1: "Stbd_Rudder"}

# ════════════════════════════════════════════════════════════════════
#  TABELAS DE REFERÊNCIA NMEA 2000
# ════════════════════════════════════════════════════════════════════

FLUID_TYPES = {
    0: "fuel", 1: "fresh_water", 2: "gray_water",
    3: "live_well", 4: "oil", 5: "black_water", 6: "gasoline",
}

TEMP_SOURCES = {
    0: "Sea", 1: "Outside", 2: "Inside", 3: "Engine_room",
    4: "Main_cabin", 5: "Live_well", 6: "Bait_well",
    7: "Refrigeration", 8: "Heating", 9: "Dew_point",
    10: "Wind_chill_apparent", 11: "Wind_chill_theoretical",
    12: "Heat_index", 13: "Freezer", 14: "Exhaust_gas",
}

GEAR_NAMES = {0: "Neutro", 1: "Frente", 2: "Re", 3: "N/D"}

# ════════════════════════════════════════════════════════════════════
#  LOGGING
# ════════════════════════════════════════════════════════════════════

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("seagauge")

# ════════════════════════════════════════════════════════════════════
#  DETECÇÃO DE MODELO
# ════════════════════════════════════════════════════════════════════

def detect_model(device_str: str) -> str:
    if not device_str:
        return "G2"
    d = device_str.upper()
    if "G4" in d: return "G4"
    if "G3" in d: return "G3"
    return "G2"

# ════════════════════════════════════════════════════════════════════
#  SESSÃO HTTP com SO_BINDTODEVICE
# ════════════════════════════════════════════════════════════════════

class BindToDeviceAdapter(HTTPAdapter):
    def __init__(self, interface, **kwargs):
        self.interface = interface
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        if self.interface and hasattr(socket, "SO_BINDTODEVICE"):
            kwargs["socket_options"] = [
                (socket.SOL_SOCKET, socket.SO_BINDTODEVICE,
                 self.interface.encode())
            ]
        super().init_poolmanager(*args, **kwargs)


def _make_session() -> requests.Session:
    s = requests.Session()
    if ETH1_INTERFACE:
        try:
            s.mount("http://", BindToDeviceAdapter(ETH1_INTERFACE))
            log.info("Sessão HTTP vinculada à interface %s", ETH1_INTERFACE)
        except Exception as e:
            log.warning("Falha ao vincular %s: %s — usando rota padrão.", ETH1_INTERFACE, e)
    return s


_session = _make_session()

# ════════════════════════════════════════════════════════════════════
#  HELPERS BINÁRIOS
# ════════════════════════════════════════════════════════════════════

def _u16(b, o): return int.from_bytes(b[o:o+2], "little")
def _u24(b, o): return int.from_bytes(b[o:o+3], "little")
def _u32(b, o): return int.from_bytes(b[o:o+4], "little")
def _s16(b, o): return int.from_bytes(b[o:o+2], "little", signed=True)
def _s32(b, o): return int.from_bytes(b[o:o+4], "little", signed=True)

def _val(v, invalid, scale, dec=2):
    return None if v == invalid else round(v * scale, dec)

def _k2c(raw, inv=0xFFFF):
    if raw == inv: return None
    c = round(raw * 0.01 - 273.15, 1)
    return c if -60 < c < 600 else None

def _r2d(v): return round(math.degrees(v), 2)

def _parse_float(s):
    try:
        return float(str(s).lower().replace("volts", "").strip())
    except (ValueError, AttributeError):
        return None

# ════════════════════════════════════════════════════════════════════
#  DECODERS PGN
# ════════════════════════════════════════════════════════════════════

def decode_126992(data):
    raw = bytes.fromhex(data)
    day, sec = _u16(raw, 1), _u32(raw, 3)
    if day == 0xFFFF or sec == 0xFFFFFFFF:
        return {"pgn": 126992, "valid": False}
    d = date(1970, 1, 1) + timedelta(days=day)
    t = sec * 0.0001
    h, m, s = int(t // 3600) % 24, int(t % 3600 // 60), t % 60
    return {"pgn": 126992, "date": str(d),
            "time": f"{h:02d}:{m:02d}:{s:05.2f}", "time_source": raw[0] & 0x0F}

def decode_127245(data):
    raw = bytes.fromhex(data)
    inst = raw[0]; dir_r = (raw[1] >> 6) & 0x03; ang_r = _s16(raw, 2)
    return {"pgn": 127245, "instance": inst,
            "rudder_name":     RUDDER_NAMES.get(inst, f"Rudder_{inst}"),
            "direction_order": {0:"No order",1:"Move to starboard",2:"Move to port",3:"N/D"}.get(dir_r,"?"),
            "angle_deg":       _r2d(ang_r * 0.0001) if ang_r != 0x7FFF else None}

def decode_127250(data):
    raw = bytes.fromhex(data)
    hdg = _u16(raw,1); dev = _s16(raw,3); var = _s16(raw,5); ref = raw[7] & 0x03
    return {"pgn": 127250,
            "heading_deg":   _r2d(hdg*0.0001) if hdg != 0xFFFF else None,
            "deviation_deg": _r2d(dev*0.0001) if dev != 0x7FFF else None,
            "variation_deg": _r2d(var*0.0001) if var != 0x7FFF else None,
            "reference":     {0:"True",1:"Magnetic",2:"Error",3:"Null"}.get(ref,"?")}

def decode_127251(data):
    raw = bytes.fromhex(data); rot = _s32(raw, 1)
    return {"pgn": 127251,
            "rate_of_turn_deg_s": round(rot*3.125e-8*57.2958,4) if rot != 0x7FFFFFFF else None}

def decode_127257(data):
    raw = bytes.fromhex(data); y,p,r = _s16(raw,1),_s16(raw,3),_s16(raw,5)
    return {"pgn": 127257,
            "yaw_deg":   _r2d(y*0.0001) if y != 0x7FFF else None,
            "pitch_deg": _r2d(p*0.0001) if p != 0x7FFF else None,
            "roll_deg":  _r2d(r*0.0001) if r != 0x7FFF else None}

def decode_127488(data):
    raw = bytes.fromhex(data); inst = raw[0]
    return {"pgn": 127488, "engine_instance": inst,
            "engine_name": ENGINE_NAMES.get(inst, f"Engine_{inst}"),
            "rpm":         _val(_u16(raw,1), 0xFFFF, 0.25, 1),
            "trim_deg":    _val(_s16(raw,3), 0x7FFF, 0.0001, 4)}

def decode_127489(data):
    raw = bytes.fromhex(data); inst = raw[0]
    hours  = _val(_u32(raw,11), 0xFFFFFFFF, 0.05, 1)
    fuel_r = _val(_u16(raw,9),  0xFFFF,     0.1,  1)
    if hours  is not None and hours  > 100_000: hours  = None
    if fuel_r is not None and fuel_r > 1_000:   fuel_r = None
    return {"pgn": 127489, "engine_instance": inst,
            "engine_name":     ENGINE_NAMES.get(inst, f"Engine_{inst}"),
            "oil_pressure_pa": _val(_u16(raw,1), 0xFFFF, 100, 0),
            "oil_temp_c":      _k2c(_u16(raw,3)),
            "coolant_temp_c":  _k2c(_u16(raw,5)),
            "alternator_v":    _val(_s16(raw,7), 0x7FFF, 0.01, 2),
            "fuel_rate_lh":    fuel_r,
            "engine_hours":    hours}

def decode_127493(data):
    raw = bytes.fromhex(data); inst = raw[0]
    return {"pgn": 127493, "engine_instance": inst,
            "engine_name":     ENGINE_NAMES.get(inst, f"Engine_{inst}"),
            "gear":            GEAR_NAMES.get(raw[1] & 0x03, "N/D"),
            "oil_pressure_pa": _val(_u16(raw,2), 0xFFFF, 100, 0),
            "oil_temp_c":      _k2c(_u16(raw,4))}

def decode_127497(data):
    raw = bytes.fromhex(data); inst = raw[0]
    used = _val(_u32(raw,1), 0xFFFFFFFF, 0.001, 3)
    rem  = _val(_u16(raw,5), 0xFFFF,     0.1,   1)
    if used is not None and used > 999_999: used = None
    return {"pgn": 127497, "engine_instance": inst,
            "engine_name":      ENGINE_NAMES.get(inst, f"Engine_{inst}"),
            "trip_fuel_used_l": used,
            "fuel_remaining_l": rem}

def decode_127505(data):
    raw = bytes.fromhex(data)
    instance   = raw[0] & 0x0F; fluid_code = (raw[0] >> 4) & 0x0F
    level      = _val(_u16(raw,1), 0xFFFF,     0.004, 2)
    capacity   = _val(_u32(raw,3), 0xFFFFFFFF, 0.1,   1)
    volume     = round(capacity * level / 100, 1) if capacity and level is not None else None
    return {"pgn": 127505, "tank_instance": instance,
            "tank_name":  TANK_NAMES.get(instance, f"Tank_{instance}"),
            "fluid_type": FLUID_TYPES.get(fluid_code, f"type_{fluid_code}"),
            "level_pct":  level, "capacity_l": capacity, "volume_l": volume}

def decode_127508(data):
    raw = bytes.fromhex(data); inst = raw[0]
    return {"pgn": 127508, "battery_instance": inst,
            "battery_name": BATTERY_NAMES.get(inst, f"Battery_{inst}"),
            "voltage_v":    _val(_u16(raw,1), 0xFFFF, 0.01, 2),
            "current_a":    _val(_s16(raw,3), 0x7FFF, 0.1,  1),
            "temp_c":       _k2c(_u16(raw,5))}

def decode_130306(data):
    raw = bytes.fromhex(data)
    spd_r = _u16(raw,1); ang_r = _u16(raw,3); ref = raw[5] & 0x07
    spd = _val(spd_r, 0xFFFF, 0.01, 2)
    return {"pgn": 130306,
            "wind_speed_ms":  spd,
            "wind_speed_kts": round(spd*1.94384,1) if spd is not None else None,
            "wind_angle_deg": _r2d(ang_r*0.0001) if ang_r != 0xFFFF else None,
            "reference":      {0:"True(North)",1:"Magnetic",2:"Apparent",
                               3:"True(Boat)",4:"True(Water)"}.get(ref,"?")}

def decode_130311(data):
    raw = bytes.fromhex(data)
    src = raw[0] & 0x3F; hum_s = (raw[0] >> 6) & 0x03
    temp = _k2c(_u16(raw,1)); hum = _val(_u16(raw,3),0xFFFF,0.004,2)
    pres = _val(_u16(raw,5),0xFFFF,100,0)
    return {"pgn": 130311,
            "temp_source":     TEMP_SOURCES.get(src, f"src_{src}"),
            "humidity_source": {0:"Inside",1:"Outside",2:"N/D"}.get(hum_s,"?"),
            "temp_c": temp, "humidity_pct": hum, "pressure_pa": pres,
            "pressure_hpa":    round(pres/100,1) if pres is not None else None}

def decode_130312(data):
    raw = bytes.fromhex(data)
    return {"pgn": 130312, "instance": raw[1],
            "source":        TEMP_SOURCES.get(raw[2], f"src_{raw[2]}"),
            "actual_temp_c": _k2c(_u16(raw,3)), "set_temp_c": _k2c(_u16(raw,5))}

def decode_130316(data):
    raw = bytes.fromhex(data)
    t_r = _u24(raw,3); s_r = _u16(raw,6)
    act  = round(t_r*0.001-273.15,2) if t_r != 0xFFFFFF else None
    setp = round(s_r*0.1  -273.15,1) if s_r != 0xFFFF   else None
    if act  is not None and not (-60 < act  < 600): act  = None
    if setp is not None and not (-60 < setp < 600): setp = None
    return {"pgn": 130316, "instance": raw[1],
            "source":        TEMP_SOURCES.get(raw[2], f"src_{raw[2]}"),
            "actual_temp_c": act, "set_temp_c": setp}

def decode_130323(data):
    raw = bytes.fromhex(data)
    spd = _val(_u16(raw,1),0xFFFF,0.01,2); ang_r = _u16(raw,3)
    pres = _val(_u16(raw,9),0xFFFF,100,0)
    return {"pgn": 130323,
            "wind_speed_ms":  spd,
            "wind_speed_kts": round(spd*1.94384,1) if spd else None,
            "wind_angle_deg": _r2d(ang_r*0.0001) if ang_r != 0xFFFF else None,
            "temp_c":         _k2c(_u16(raw,5)),
            "humidity_pct":   _val(_u16(raw,7),0xFFFF,0.004,2),
            "pressure_pa":    pres,
            "pressure_hpa":   round(pres/100,1) if pres else None}

def decode_130944(data):
    raw = bytes.fromhex(data)
    text = raw[8:].decode("ascii", errors="ignore").replace("\x00"," ").strip()
    parts = text.split()
    return {"pgn": 130944,
            "device_name": parts[0] if parts else text,
            "serial":      parts[1] if len(parts) > 1 else None}


PGN_DECODERS = {
    "01FF80": (decode_130944, "product_info"),
    "01F010": (decode_126992, "system_time"),
    "01F200": (decode_127488, "engines"),
    "01F201": (decode_127489, "engines"),
    "01F20D": (decode_127493, "transmission"),
    "01F209": (decode_127497, "trip"),
    "01F211": (decode_127505, "tanks"),
    "01F214": (decode_127508, "batteries"),
    "01F0F5": (decode_127245, "rudder"),
    "01F11A": (decode_127250, "heading"),
    "01F11B": (decode_127251, "rate_of_turn"),
    "01F121": (decode_127257, "attitude"),
    "01FD02": (decode_130306, "wind"),
    "01FD07": (decode_130311, "environment"),
    "01FD08": (decode_130312, "temperatures"),
    "01FD0C": (decode_130316, "temperatures"),
    "01FD13": (decode_130323, "meteorology"),
}

# ════════════════════════════════════════════════════════════════════
#  PARSER G4 — campos exclusivos
# ════════════════════════════════════════════════════════════════════

def parse_g4_extras(root) -> dict:
    extras = {}
    fuel_flow = {}
    for i in range(1, 4):
        v = _parse_float(root.findtext(f"FuelFlow{i}", ""))
        if v is not None:
            fuel_flow[ENGINE_NAMES.get(i-1, f"Engine_{i-1}")] = v
    if fuel_flow:
        extras["fuel_flow_lh"] = fuel_flow
    relay_raw = root.findtext("RelayStatus", "").strip()
    if relay_raw:
        try:
            ri = int(relay_raw,16) if relay_raw.startswith(("0x","0X")) else int(relay_raw)
            extras["relay_status"] = {f"relay_{i+1}": bool(ri & (1<<i)) for i in range(4)}
        except ValueError:
            pass
    runtimes = {}
    for i in range(1, 5):
        v = _parse_float(root.findtext(f"IndicatorRuntime{i}", ""))
        if v is not None:
            runtimes[f"runtime_{i}_h"] = v
    if runtimes:
        extras["indicator_runtimes"] = runtimes
    return extras

# ════════════════════════════════════════════════════════════════════
#  AQUISIÇÃO HTTP
# ════════════════════════════════════════════════════════════════════

def fetch_xml():
    try:
        resp = _session.get(SEAGAUGE_URL, timeout=5)
        resp.raise_for_status()
        return ET.fromstring(resp.text)
    except requests.exceptions.ConnectionError:
        log.error("Sem conexão com %s", SEAGAUGE_URL)
    except requests.exceptions.Timeout:
        log.error("Timeout (%s)", SEAGAUGE_URL)
    except requests.exceptions.HTTPError as e:
        log.error("HTTP %s", e)
    except ET.ParseError as e:
        log.error("XML inválido: %s", e)
    return None

# ════════════════════════════════════════════════════════════════════
#  MONTAGEM DO JSON
# ════════════════════════════════════════════════════════════════════

def build_json(root) -> dict:
    now   = datetime.now().isoformat(timespec="seconds")
    model = detect_model(root.findtext("DEVICE", ""))

    voltages = {}
    for tag, name in [("Volt","battery_1"),("Volt2","battery_2"),
                      ("Volt3","battery_3"),("Volt4","sensor_4v")]:
        v = _parse_float(root.findtext(tag, ""))
        if v is not None:
            voltages[name] = v

    sw_bits  = root.findtext("SwitchStatus", "00000000")
    switches = {f"switch_{i+1}": (b == "1") for i, b in enumerate(sw_bits)}

    device_info = {
        "model":             model,
        "device":            root.findtext("DEVICE"),
        "hw_id":             root.findtext("HWID"),
        "fw_id":             root.findtext("FWID"),
        "rtc":               root.findtext("RTC"),
        "sd_log":            root.findtext("SDLogMode") == "1",
        "log_file":          root.findtext("LogFileName"),
        "uart1_mode":        root.findtext("UART1MODE"),
        "time_source":       root.findtext("TimeSource"),
        "analog_mode":       root.findtext("AnalogMode"),
        "sflag":             root.findtext("Sflag"),
        "pgn127501_enabled": root.findtext("PGN127501") == "1",
        "pgn127508_enabled": root.findtext("PGN127508") == "1",
        "pgn126992_enabled": root.findtext("PGN126992") == "1",
        "http_post_enabled": root.findtext("HpptPostEnable") == "1",
    }

    g4_extras = parse_g4_extras(root) if model == "G4" else {}

    n2k_text = root.findtext("N2Kbuffer", "")
    linhas   = re.findall(r'\$PCDIN[^\$\r\n]+', n2k_text)

    acc = {
        "tanks": {}, "engines": {}, "batteries": {},
        "transmission": {}, "trip": {}, "rudder": {},
        "temperatures": [],
        "wind": None, "environment": None, "heading": None,
        "attitude": None, "rate_of_turn": None,
        "meteorology": None, "system_time": None, "product_info": None,
    }

    _name_key = {
        "tanks":        "tank_name",
        "batteries":    "battery_name",
        "transmission": "engine_name",
        "trip":         "engine_name",
        "rudder":       "rudder_name",
    }

    for linha in linhas:
        if "*" in linha:
            linha = linha[:linha.index("*")]
        parts = linha.strip().split(",")
        if len(parts) < 5:
            continue
        entry = PGN_DECODERS.get(parts[1].upper())
        if not entry:
            continue
        decoder, group = entry
        try:
            result = decoder(parts[4])
        except Exception as exc:
            log.debug("Erro PGN %s: %s", parts[1], exc)
            continue

        if group == "engines":
            key = result["engine_name"]
            if key not in acc["engines"]:
                acc["engines"][key] = {}
            acc["engines"][key].update(
                {k: v for k, v in result.items()
                 if k not in ("pgn","engine_instance","engine_name") and v is not None}
            )
            acc["engines"][key]["engine_name"] = key

        elif group in _name_key:
            key = result[_name_key[group]]
            if key not in acc[group]:
                acc[group][key] = result

        elif group == "temperatures":
            src = result.get("source","unknown"); inst = result.get("instance")
            if not any(t.get("source")==src and t.get("instance")==inst
                       for t in acc["temperatures"]):
                acc["temperatures"].append(result)

        elif group in acc and acc[group] is None:
            acc[group] = result

    alerts = {}
    for name, v in voltages.items():
        if "battery" in name:
            if v <= ALERTA_VOLT_CRITICO: alerts[name] = f"CRITICO {v:.2f}V"
            elif v <= ALERTA_VOLT_BAIXO: alerts[name] = f"BAIXO {v:.2f}V"
    for name, t in acc["tanks"].items():
        lvl = t.get("level_pct")
        if lvl is not None and lvl <= ALERTA_TANK_BAIXO:
            alerts[f"tank_{name}"] = f"BAIXO {lvl:.1f}%"

    return {
        "timestamp": now, "model": model, "device": device_info,
        "voltages_v": voltages, "switches": switches,
        "tanks": acc["tanks"], "batteries": acc["batteries"],
        "engines": acc["engines"], "transmission": acc["transmission"],
        "trip": acc["trip"], "rudder": acc["rudder"],
        "temperatures": acc["temperatures"],
        "wind": acc["wind"], "environment": acc["environment"],
        "heading": acc["heading"], "attitude": acc["attitude"],
        "rate_of_turn": acc["rate_of_turn"],
        "meteorology": acc["meteorology"],
        "system_time": acc["system_time"],
        "product_info": acc["product_info"],
        "g4_extras": g4_extras, "alerts": alerts,
    }

# ════════════════════════════════════════════════════════════════════
#  MQTT — usa paho-mqtt 2.x com CallbackAPIVersion
# ════════════════════════════════════════════════════════════════════

_mqtt_client = None


def mqtt_connect():
    global _mqtt_client
    if not MQTT_ENABLE:
        return None
    try:
        cid = MQTT_PREFIX.replace("/","-").replace(" ","_")

        # paho-mqtt 2.x: obrigatório passar CallbackAPIVersion
        # VERSION1 mantém a assinatura de callbacks compatível com código existente
        client = mqtt.Client(
            callback_api_version=CallbackAPIVersion.VERSION1,
            client_id=cid,
            clean_session=True,
        )
        client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
        if MQTT_TLS:
            client.tls_set()

        def on_connect(c, userdata, flags, rc):
            if rc == 0:
                log.info("MQTT OK — %s:%d  client_id=%s", MQTT_BROKER, MQTT_PORT, cid)
            else:
                errs = {1:"versão incorreta",2:"client_id inválido",3:"broker indisponível",
                        4:"credenciais incorretas",5:"não autorizado"}
                log.error("MQTT falhou: %s (rc=%d)", errs.get(rc,"?"), rc)

        def on_disconnect(c, userdata, rc):
            if rc != 0:
                log.warning("MQTT desconectado (rc=%d) — reconectará automaticamente.", rc)

        client.on_connect    = on_connect
        client.on_disconnect = on_disconnect
        client.connect(MQTT_BROKER, MQTT_PORT, keepalive=MQTT_KEEPALIVE)
        client.loop_start()
        _mqtt_client = client
        return client
    except Exception as e:
        log.error("Falha ao conectar MQTT: %s", e)
        return None


def _pub(topic, value):
    if _mqtt_client is None or value is None:
        return
    full = f"{MQTT_PREFIX}/{topic}"
    if isinstance(value, (dict, list)):
        payload = json.dumps(value, ensure_ascii=False)
    elif isinstance(value, bool):
        payload = "true" if value else "false"
    else:
        payload = str(value)
    try:
        _mqtt_client.publish(full, payload, qos=MQTT_QOS, retain=MQTT_RETAIN)
    except Exception as e:
        log.warning("Pub falhou %s: %s", full, e)


def mqtt_publish(data: dict):
    if _mqtt_client is None:
        return

    _pub("model",        data["model"])
    _pub("voltages/_ts", data["timestamp"])

    for name, val in data["voltages_v"].items():
        _pub(f"voltages/{name}", val)
    for name, val in data["switches"].items():
        _pub(f"switches/{name}", val)

    for tname, t in data["tanks"].items():
        b = f"tanks/{tname}"
        _pub(f"{b}/level_pct",  t.get("level_pct"))
        _pub(f"{b}/volume_l",   t.get("volume_l"))
        _pub(f"{b}/capacity_l", t.get("capacity_l"))
        _pub(f"{b}/fluid_type", t.get("fluid_type"))

    for bname, bd in data["batteries"].items():
        b = f"batteries/{bname}"
        _pub(f"{b}/voltage_v", bd.get("voltage_v"))
        _pub(f"{b}/current_a", bd.get("current_a"))
        _pub(f"{b}/temp_c",    bd.get("temp_c"))

    for ename, e in data["engines"].items():
        b = f"engines/{ename}"
        for field in ("rpm","trim_deg","oil_pressure_pa","oil_temp_c",
                      "coolant_temp_c","alternator_v","fuel_rate_lh","engine_hours"):
            _pub(f"{b}/{field}", e.get(field))

    for ename, t in data["transmission"].items():
        b = f"transmission/{ename}"
        _pub(f"{b}/gear",            t.get("gear"))
        _pub(f"{b}/oil_pressure_pa", t.get("oil_pressure_pa"))
        _pub(f"{b}/oil_temp_c",      t.get("oil_temp_c"))

    for ename, t in data["trip"].items():
        b = f"trip/{ename}"
        _pub(f"{b}/trip_fuel_used_l", t.get("trip_fuel_used_l"))
        _pub(f"{b}/fuel_remaining_l", t.get("fuel_remaining_l"))

    for rname, r in data["rudder"].items():
        _pub(f"rudder/{rname}/angle_deg", r.get("angle_deg"))

    for t in data["temperatures"]:
        src = t.get("source","unknown")
        _pub(f"temperatures/{src}/actual_temp_c", t.get("actual_temp_c"))
        _pub(f"temperatures/{src}/set_temp_c",    t.get("set_temp_c"))

    if data["wind"]:
        w = data["wind"]
        _pub("wind/speed_ms",  w.get("wind_speed_ms"))
        _pub("wind/speed_kts", w.get("wind_speed_kts"))
        _pub("wind/angle_deg", w.get("wind_angle_deg"))
        _pub("wind/reference", w.get("reference"))

    if data["environment"]:
        e = data["environment"]
        _pub("environment/temp_c",       e.get("temp_c"))
        _pub("environment/humidity_pct", e.get("humidity_pct"))
        _pub("environment/pressure_hpa", e.get("pressure_hpa"))

    if data["heading"]:
        h = data["heading"]
        _pub("heading/heading_deg",   h.get("heading_deg"))
        _pub("heading/deviation_deg", h.get("deviation_deg"))
        _pub("heading/variation_deg", h.get("variation_deg"))
        _pub("heading/reference",     h.get("reference"))

    if data["attitude"]:
        a = data["attitude"]
        _pub("attitude/yaw_deg",   a.get("yaw_deg"))
        _pub("attitude/pitch_deg", a.get("pitch_deg"))
        _pub("attitude/roll_deg",  a.get("roll_deg"))

    if data["rate_of_turn"]:
        _pub("rate_of_turn/deg_s", data["rate_of_turn"].get("rate_of_turn_deg_s"))

    if data["meteorology"]:
        m = data["meteorology"]
        _pub("meteorology/temp_c",         m.get("temp_c"))
        _pub("meteorology/humidity_pct",   m.get("humidity_pct"))
        _pub("meteorology/pressure_hpa",   m.get("pressure_hpa"))
        _pub("meteorology/wind_speed_kts", m.get("wind_speed_kts"))

    g4 = data.get("g4_extras", {})
    for ename, val in g4.get("fuel_flow_lh", {}).items():
        _pub(f"g4/fuel_flow_lh/{ename}", val)
    for relay, state in g4.get("relay_status", {}).items():
        _pub(f"g4/relay/{relay}", state)
    for k, v in g4.get("indicator_runtimes", {}).items():
        _pub(f"g4/indicator/{k}", v)

    for field in ("device","hw_id","fw_id","rtc","time_source"):
        _pub(f"device/{field}", data["device"].get(field))

    _pub("alerts", data["alerts"] or {})
    _pub("status", {k: v for k, v in data.items()})
    log.info("MQTT → %s/#", MQTT_PREFIX)

# ════════════════════════════════════════════════════════════════════
#  OUTPUT CONSOLE
# ════════════════════════════════════════════════════════════════════

def print_summary(data):
    sep = "=" * 64
    print(f"\n{sep}")
    print(f"  SeaGauge {data['model']}  |  {data['timestamp']}  |  {MQTT_PREFIX}")
    print(sep)

    if data["voltages_v"]:
        print("\n  VOLTAGENS (XML direto):")
        for k, v in data["voltages_v"].items():
            flag = ""
            if "battery" in k:
                if v <= ALERTA_VOLT_CRITICO: flag = "  !! CRITICO"
                elif v <= ALERTA_VOLT_BAIXO: flag = "  ! BAIXO"
            print(f"    {k:<20} {v:>6.2f} V{flag}")

    if data["batteries"]:
        print("\n  BATERIAS N2K (PGN 127508):")
        for name, b in data["batteries"].items():
            v = f"{b['voltage_v']:.2f}V" if b.get("voltage_v") is not None else "-"
            c = f"{b['current_a']:.1f}A" if b.get("current_a") is not None else "-"
            t = f"{b['temp_c']:.1f}C"    if b.get("temp_c") is not None    else "-"
            print(f"    {name:<14}  {v:<10} {c:<10} {t}")

    if data["tanks"]:
        print("\n  TANQUES (PGN 127505):")
        for name, t in data["tanks"].items():
            lvl  = t.get("level_pct")
            bar  = "#" * int((lvl or 0) / 5)
            pct  = f"{lvl:.1f}%" if lvl is not None else "N/D"
            vol  = (f"{t['volume_l']:.0f}L/{t['capacity_l']:.0f}L"
                    if t.get("volume_l") is not None else "")
            flag = "  ! BAIXO" if lvl is not None and lvl <= ALERTA_TANK_BAIXO else ""
            print(f"    {name:<12} {pct:>7}  {vol:<14}  [{bar:<20}]{flag}")

    if data["engines"]:
        print("\n  MOTORES (PGN 127488+127489):")
        for name, e in data["engines"].items():
            def f(key, unit, fmt="{}"):
                v = e.get(key)
                return fmt.format(v)+unit if v is not None else "-"
            print(f"    {name:<8}  RPM:{f('rpm',' ','{:.0f}'):<8}"
                  f" Resfr:{f('coolant_temp_c','C','{:.1f}'):<7}"
                  f" Alt:{f('alternator_v','V','{:.2f}'):<7}"
                  f" Horas:{f('engine_hours','h','{:.1f}')}")

    if data["transmission"]:
        print("\n  TRANSMISSÃO (PGN 127493):")
        for name, t in data["transmission"].items():
            print(f"    {name:<8}  Marcha:{t.get('gear','-'):<7}"
                  f"  P:{t.get('oil_pressure_pa','-')} Pa"
                  f"  T:{t.get('oil_temp_c','-')} C")

    if data["heading"]:
        h = data["heading"]
        print(f"\n  RUMO: {h.get('heading_deg','-')} deg  [{h.get('reference','-')}]")

    if data["attitude"]:
        a = data["attitude"]
        print(f"  ATITUDE: Pitch={a.get('pitch_deg','-')}"
              f"  Roll={a.get('roll_deg','-')}"
              f"  Yaw={a.get('yaw_deg','-')} deg")

    if data["wind"]:
        w = data["wind"]
        print(f"  VENTO: {w.get('wind_speed_kts','-')} kts"
              f"  {w.get('wind_angle_deg','-')} deg  [{w.get('reference','-')}]")

    if data["environment"]:
        e = data["environment"]
        print(f"  AMBIENTE: {e.get('temp_c','-')}C"
              f"  Umid:{e.get('humidity_pct','-')}%"
              f"  Pres:{e.get('pressure_hpa','-')} hPa")

    if data["temperatures"]:
        print("  TEMPS: " + "  ".join(
            f"{t['source']}={t.get('actual_temp_c','-')}C"
            for t in data["temperatures"]
        ))

    g4 = data.get("g4_extras", {})
    if g4:
        print("\n  G4 EXTRAS:")
        for ename, val in g4.get("fuel_flow_lh", {}).items():
            print(f"    FuelFlow {ename}: {val} L/h")
        for relay, state in g4.get("relay_status", {}).items():
            print(f"    {relay}: {'ON' if state else 'OFF'}")

    if data["alerts"]:
        print("\n  !! ALERTAS:")
        for k, msg in data["alerts"].items():
            print(f"    !! {k}: {msg}")

    mqtt_st = "publicado" if MQTT_ENABLE and _mqtt_client else "desativado"
    print(f"\n  MQTT: {mqtt_st}  prefix={MQTT_PREFIX}")
    print(sep + "\n")

# ════════════════════════════════════════════════════════════════════
#  PERSISTÊNCIA LOCAL (opcional)
# ════════════════════════════════════════════════════════════════════

def save_json(data):
    with open("seagauge_latest.json", "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)

def save_jsonl(data):
    with open("seagauge_history.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(data, ensure_ascii=False) + "\n")

# ════════════════════════════════════════════════════════════════════
#  MAIN
# ════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    log.info("SeaGauge Monitor — G2/G3/G4 | paho-mqtt 2.x")
    log.info("URL      : %s", SEAGAUGE_URL)
    log.info("Interface: %s", ETH1_INTERFACE or "(rota padrão do SO)")
    log.info("MQTT     : %s → %s:%d  prefix=%s",
             "ATIVO" if MQTT_ENABLE else "OFF",
             MQTT_BROKER, MQTT_PORT, MQTT_PREFIX)
    log.info("Intervalo: %ds", INTERVALO)

    if MQTT_ENABLE:
        mqtt_connect()
        time.sleep(1)

    _fail_count = 0
    _MAX_FAILS  = 10

    try:
        while True:
            root = fetch_xml()
            if root is not None:
                _fail_count = 0
                data = build_json(root)
                print_summary(data)
                if MQTT_ENABLE:
                    mqtt_publish(data)
                if SALVAR_JSON:
                    save_json(data)
                if SALVAR_LOG:
                    save_jsonl(data)
            else:
                _fail_count += 1
                if _fail_count >= _MAX_FAILS:
                    log.warning("%d falhas consecutivas — recriando sessão HTTP...", _fail_count)
                    _session = _make_session()
                    if MQTT_ENABLE and _mqtt_client:
                        try:
                            _mqtt_client.reconnect()
                        except Exception:
                            mqtt_connect()
                    _fail_count = 0

            time.sleep(INTERVALO)

    except KeyboardInterrupt:
        log.info("Interrompido pelo usuário.")
    finally:
        if _mqtt_client:
            _mqtt_client.loop_stop()
            _mqtt_client.disconnect()
            log.info("MQTT desconectado.")
