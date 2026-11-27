"""Water quality assessment against Kenyan (KS EAS 12) / WHO drinking-water guidance.

Pure functions, no database access, so they are easy to test and reuse
(e.g. on a Raspberry Pi at a kiosk, or inside a field-test SMS handler).
"""

SAFE, CAUTION, UNSAFE = "safe", "caution", "unsafe"
_RANK = {SAFE: 0, CAUTION: 1, UNSAFE: 2}

# Metric names accepted by the system and their common aliases.
METRIC_ALIASES = {
    "ph": "ph",
    "turbidity": "turbidity_ntu", "turb": "turbidity_ntu", "ntu": "turbidity_ntu",
    "turbidity_ntu": "turbidity_ntu",
    "chlorine": "chlorine_mgl", "cl": "chlorine_mgl", "frc": "chlorine_mgl",
    "chlorine_mgl": "chlorine_mgl", "klorini": "chlorine_mgl",
    "tds": "tds_mgl", "tds_mgl": "tds_mgl",
    "ec": "ec_uscm", "ec_uscm": "ec_uscm", "conductivity": "ec_uscm",
    "ecoli": "ecoli_cfu", "e.coli": "ecoli_cfu", "ecoli_cfu": "ecoli_cfu",
    "h2s": "h2s_positive", "h2s_positive": "h2s_positive",
    "temp": "temperature_c", "temperature": "temperature_c", "temperature_c": "temperature_c",
    "pressure": "pressure_bar", "pressure_bar": "pressure_bar", "p": "pressure_bar",
    "flow": "flow_m3h", "flow_m3h": "flow_m3h",
}

QUALITY_METRICS = {"ph", "turbidity_ntu", "chlorine_mgl", "tds_mgl", "ec_uscm",
                   "ecoli_cfu", "h2s_positive"}

# EC (uS/cm) -> TDS (mg/L) conversion factor typical for natural waters.
EC_TO_TDS = 0.65


def normalise_metric(name):
    return METRIC_ALIASES.get(str(name).strip().lower())


def _issue(metric, value, level, en, sw):
    return {"metric": metric, "value": value, "level": level, "msg_en": en, "msg_sw": sw}


def assess(sample):
    """Assess one sample: dict of metric -> value.

    Returns {"status", "issues", "advice_en", "advice_sw", "flags"}.
    Missing metrics are simply not assessed.
    """
    s = {}
    for k, v in sample.items():
        m = normalise_metric(k)
        if m is None or v is None:
            continue
        try:
            s[m] = float(v)
        except (TypeError, ValueError):
            continue
    if "tds_mgl" not in s and "ec_uscm" in s:
        s["tds_mgl"] = round(s["ec_uscm"] * EC_TO_TDS, 1)

    issues = []
    flags = set()

    ph = s.get("ph")
    if ph is not None:
        if ph < 6.0 or ph > 9.5:
            issues.append(_issue("ph", ph, UNSAFE, f"pH {ph:g} is far outside 6.5-8.5",
                                 f"pH {ph:g} iko nje kabisa ya kiwango 6.5-8.5"))
        elif ph < 6.5 or ph > 8.5:
            issues.append(_issue("ph", ph, CAUTION, f"pH {ph:g} is outside 6.5-8.5",
                                 f"pH {ph:g} iko nje ya kiwango 6.5-8.5"))

    turb = s.get("turbidity_ntu")
    if turb is not None:
        if turb > 5:
            issues.append(_issue("turbidity_ntu", turb, UNSAFE,
                                 f"Turbidity {turb:g} NTU is above the 5 NTU limit",
                                 f"Maji ni machafu (NTU {turb:g}, kikomo ni 5)"))
            flags.add("turbid")
        elif turb > 1:
            issues.append(_issue("turbidity_ntu", turb, CAUTION,
                                 f"Turbidity {turb:g} NTU reduces chlorine effectiveness",
                                 f"Maji yana tope kidogo (NTU {turb:g})"))
            flags.add("turbid")

    cl = s.get("chlorine_mgl")
    if cl is not None:
        if cl > 5:
            issues.append(_issue("chlorine_mgl", cl, UNSAFE,
                                 f"Chlorine {cl:g} mg/L exceeds the 5 mg/L maximum",
                                 f"Klorini {cl:g} mg/L imezidi kikomo cha 5"))
        elif cl < 0.2:
            issues.append(_issue("chlorine_mgl", cl, CAUTION,
                                 f"Free chlorine {cl:g} mg/L is below 0.2 - no protection against germs",
                                 f"Klorini {cl:g} mg/L ni kidogo mno (chini ya 0.2) - hakuna kinga dhidi ya vijidudu"))
            flags.add("low_chlorine")

    tds = s.get("tds_mgl")
    if tds is not None:
        if tds > 1500:
            issues.append(_issue("tds_mgl", tds, UNSAFE,
                                 f"TDS {tds:g} mg/L - very salty (possible seawater intrusion)",
                                 f"Chumvi nyingi sana (TDS {tds:g}) - huenda maji ya bahari yameingia"))
            flags.add("saline")
        elif tds > 1000:
            issues.append(_issue("tds_mgl", tds, CAUTION,
                                 f"TDS {tds:g} mg/L - salty taste",
                                 f"Maji yana chumvi (TDS {tds:g})"))
            flags.add("saline")

    ecoli = s.get("ecoli_cfu")
    h2s = s.get("h2s_positive")
    if (ecoli is not None and ecoli > 0) or (h2s is not None and h2s >= 1):
        issues.append(_issue("ecoli_cfu", ecoli if ecoli is not None else h2s, UNSAFE,
                             "Faecal contamination detected (E. coli / H2S test positive)",
                             "Vijidudu vya kinyesi vimepatikana kwenye maji"))
        flags.add("faecal")

    # Combined signal: dirty water with no chlorine in a piped network usually
    # means sewage/ground water is being sucked into a leaking pipe during
    # supply interruptions (intrusion). Escalate.
    if "turbid" in flags and "low_chlorine" in flags:
        issues.append(_issue("intrusion", None, UNSAFE,
                             "Turbid water with no chlorine: likely contamination entering through a leak",
                             "Maji machafu bila klorini: huenda uchafu unaingia kupitia bomba linalovuja"))
        flags.add("intrusion")

    status = SAFE
    for i in issues:
        if _RANK[i["level"]] > _RANK[status]:
            status = i["level"]

    if status == UNSAFE:
        en = "Do NOT drink without boiling or treating with chlorine (e.g. WaterGuard)."
        sw = "USINYWE bila kuchemsha au kutibu kwa klorini (k.m. WaterGuard)."
    elif status == CAUTION:
        en = "Use with caution: boil drinking water, especially for children."
        sw = "Tahadhari: chemsha maji ya kunywa, hasa kwa watoto."
    else:
        en = "Water meets drinking-water guidelines."
        sw = "Maji ni salama kwa matumizi."

    return {"status": status, "issues": issues, "advice_en": en, "advice_sw": sw,
            "flags": sorted(flags), "values": s}


def worst(statuses):
    out = SAFE
    for st in statuses:
        if st in _RANK and _RANK[st] > _RANK[out]:
            out = st
    return out
