#!/usr/bin/env python3
"""
Convierte el GTFS oficial de TransMilenio (GTFS.zip, ~115 MB) en un archivo
pequeño (datos/red.json) que la app puede cargar en el celular.

Uso:  python3 construir_red.py GTFS.zip datos/red.json [version]

Contenido de red.json (todo en listas para que pese poco):
  v        : versión del GTFS (fecha de modificación)
  agencias : [nombre, ...]
  rutas    : [[route_id, nombre_corto, nombre_largo, color, color_texto, agencia_idx, tipo], ...]
  paradas  : [[stop_id, nombre, lat, lon, padre_idx(-1 si no tiene), codigo], ...]
  patrones : [[ruta_idx, destino, [parada_idx...], [segundos_acumulados...], n_viajes, sentido], ...]
"""
import csv
import io
import json
import sys
import zipfile
from collections import defaultdict

MAX_PATRONES_POR_RUTA = 6


def abrir(z, nombre):
    """Abre un .txt del zip como CSV (tolera BOM y mayúsculas en el nombre)."""
    for n in z.namelist():
        if n.lower().split("/")[-1] == nombre:
            f = io.TextIOWrapper(z.open(n), encoding="utf-8-sig", newline="")
            return csv.DictReader(f)
    return None


def a_segundos(t):
    t = (t or "").strip()
    if not t:
        return None
    try:
        h, m, s = t.split(":")
        return int(h) * 3600 + int(m) * 60 + int(s)
    except ValueError:
        return None


def interpolar(tiempos):
    """Rellena tiempos vacíos (paradas sin hora) de forma lineal."""
    n = len(tiempos)
    conocidos = [i for i, t in enumerate(tiempos) if t is not None]
    if not conocidos:
        return [i * 90 for i in range(n)]  # sin horas: 1,5 min por parada
    out = list(tiempos)
    for i in range(conocidos[0]):
        out[i] = tiempos[conocidos[0]]
    for i in range(conocidos[-1] + 1, n):
        out[i] = tiempos[conocidos[-1]]
    for a, b in zip(conocidos, conocidos[1:]):
        for i in range(a + 1, b):
            out[i] = tiempos[a] + (tiempos[b] - tiempos[a]) * (i - a) / (b - a)
    return out


def main(ruta_zip, salida, version=""):
    z = zipfile.ZipFile(ruta_zip)

    # Agencias
    agencias, agencia_idx = [], {}
    r = abrir(z, "agency.txt")
    if r:
        for row in r:
            aid = row.get("agency_id", "") or ""
            agencia_idx[aid] = len(agencias)
            agencias.append((row.get("agency_name") or aid).strip())

    # Rutas
    rutas, ruta_idx = [], {}
    for row in abrir(z, "routes.txt"):
        rid = row["route_id"]
        ruta_idx[rid] = len(rutas)
        rutas.append([
            rid,
            (row.get("route_short_name") or "").strip(),
            (row.get("route_long_name") or "").strip(),
            (row.get("route_color") or "").strip().upper(),
            (row.get("route_text_color") or "").strip().upper(),
            agencia_idx.get(row.get("agency_id", "") or "", 0 if agencias else -1),
            int(row.get("route_type") or 3),
        ])

    # Viajes
    viaje_ruta, viaje_destino, viaje_dir = {}, {}, {}
    for row in abrir(z, "trips.txt"):
        if row["route_id"] in ruta_idx:
            viaje_ruta[row["trip_id"]] = row["route_id"]
            viaje_destino[row["trip_id"]] = (row.get("trip_headsign") or "").strip()
            d = (row.get("direction_id") or "").strip()
            viaje_dir[row["trip_id"]] = int(d) if d.isdigit() else -1

    # Horarios (archivo enorme: se lee en flujo)
    por_viaje = defaultdict(list)
    for row in abrir(z, "stop_times.txt"):
        tid = row["trip_id"]
        if tid not in viaje_ruta:
            continue
        try:
            seq = int(row["stop_sequence"])
        except (ValueError, KeyError):
            continue
        t = a_segundos(row.get("arrival_time")) or a_segundos(row.get("departure_time"))
        por_viaje[tid].append((seq, row["stop_id"], t))

    # Agrupar viajes iguales en "patrones" (misma ruta y mismas paradas)
    patrones = {}  # (route_id, tuple(stops)) -> dict
    for tid, filas in por_viaje.items():
        filas.sort()
        stops = tuple(f[1] for f in filas)
        if len(stops) < 2:
            continue
        tiempos = interpolar([f[2] for f in filas])
        base = tiempos[0]
        offs = [max(0.0, t - base) for t in tiempos]
        clave = (viaje_ruta[tid], stops)
        p = patrones.get(clave)
        if p is None:
            p = patrones[clave] = {"suma": [0.0] * len(stops), "n": 0, "destinos": defaultdict(int), "dir": defaultdict(int)}
        p["n"] += 1
        p["dir"][viaje_dir.get(tid, -1)] += 1
        p["suma"] = [a + b for a, b in zip(p["suma"], offs)]
        if viaje_destino.get(tid):
            p["destinos"][viaje_destino[tid]] += 1
    del por_viaje

    # Quedarse con los patrones más usados de cada ruta
    por_ruta = defaultdict(list)
    for (rid, stops), p in patrones.items():
        por_ruta[rid].append((p["n"], stops, p))

    # Paradas
    todas = {}
    for row in abrir(z, "stops.txt"):
        todas[row["stop_id"]] = row

    usadas = set()
    elegidos = []
    for rid, lista in por_ruta.items():
        lista.sort(key=lambda x: (-x[0], -len(x[1])))
        for n, stops, p in lista[:MAX_PATRONES_POR_RUTA]:
            elegidos.append((rid, stops, p))
            usadas.update(stops)

    # incluir estaciones "padre" de las paradas usadas
    padres = set()
    for sid in usadas:
        ps = (todas.get(sid, {}).get("parent_station") or "").strip()
        if ps and ps in todas:
            padres.add(ps)

    paradas, parada_idx = [], {}

    def agregar(sid):
        row = todas.get(sid)
        if row is None:
            row = {"stop_name": sid, "stop_lat": "0", "stop_lon": "0"}
        parada_idx[sid] = len(paradas)
        try:
            lat = round(float(row.get("stop_lat") or 0), 5)
            lon = round(float(row.get("stop_lon") or 0), 5)
        except ValueError:
            lat = lon = 0
        paradas.append([sid, (row.get("stop_name") or sid).strip(), lat, lon, -1,
                        (row.get("stop_code") or "").strip()])

    for sid in sorted(padres):
        agregar(sid)
    for sid in sorted(usadas):
        if sid not in parada_idx:
            agregar(sid)
    for sid in usadas:
        ps = (todas.get(sid, {}).get("parent_station") or "").strip()
        if ps in parada_idx:
            paradas[parada_idx[sid]][4] = parada_idx[ps]

    salida_patrones = []
    for rid, stops, p in elegidos:
        n = p["n"]
        acum = [int(round(s / n)) for s in p["suma"]]
        if p["destinos"]:
            destino = max(p["destinos"].items(), key=lambda kv: kv[1])[0]
        else:
            destino = paradas[parada_idx[stops[-1]]][1]
        sentido = max(p["dir"].items(), key=lambda kv: kv[1])[0] if p["dir"] else -1
        salida_patrones.append([ruta_idx[rid], destino, [parada_idx[s] for s in stops], acum, n, sentido])

    datos = {
        "v": version,
        "agencias": agencias,
        "rutas": rutas,
        "paradas": paradas,
        "patrones": salida_patrones,
    }
    with open(salida, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Listo: {len(rutas)} rutas, {len(paradas)} paradas, {len(salida_patrones)} recorridos -> {salida}")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "")
