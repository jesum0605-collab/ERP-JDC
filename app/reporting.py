"""Reglas puras para la lectura gerencial SIG.

Las funciones reciben filas ya consultadas y no conocen Flask ni la base de datos.
Cuando faltan datos devuelven una lectura neutral, nunca una anomalía inventada.
"""

THRESHOLDS = {
    "phase_gap_pp": 15.0,
    "labor_growth_ratio": 0.10,
    "material_advance_gap_pp": 15.0,
    "crew_performance_drop_pp": 15.0,
    "driver_delayed_fronts": 2,
}


def _num(row, key, default=0.0):
    try:
        value = row.get(key, default) if hasattr(row, "get") else row[key]
        return float(value or 0)
    except (TypeError, ValueError, KeyError):
        return float(default)


def _pct(value):
    return max(0.0, min(100.0, float(value or 0)))


def phase_gap(phase):
    manual = _pct(_num(phase, "manual_progress", _num(phase, "progress_percent")))
    method = str(phase.get("progress_method") or "manual")
    denominator = _num(phase, "planned_quantity" if method == "quantity" else "planned_value")
    executed = _num(phase, "executed_quantity" if method == "quantity" else "executed_value")
    calculated = _pct(executed / denominator * 100) if method in {"quantity", "value"} and denominator > 0 else None
    if calculated is None or abs(manual - calculated) < THRESHOLDS["phase_gap_pp"]:
        return None
    return {"rule": "phase_gap", "severity": "medium", "entity_id": phase.get("id"), "title": "Brecha entre avance reportado y calculado", "reading": f"{manual:.1f}% manual frente a {calculated:.1f}% por {method}; revisar acta o medición."}


def labor_without_progress(project):
    budget = _num(project, "budget")
    labor = _num(project, "labor_current")
    prior_labor = _num(project, "labor_prior")
    progress = _pct(_num(project, "progress_percent"))
    if prior_labor <= 0 or labor <= prior_labor or progress <= 0:
        return None
    growth = (labor - prior_labor) / prior_labor
    if growth > THRESHOLDS["labor_growth_ratio"] and progress < 50:
        return {"rule": "labor_without_progress", "severity": "high", "entity_id": project.get("id"), "title": "Costo laboral crece sin avance equivalente", "reading": f"El costo laboral creció {growth:.1%} con {progress:.1f}% de avance; revisar reprocesos, rendimiento o alcance."}
    return None


def payroll_without_assignment(item):
    if _num(item, "active", 1) <= 0:
        return None
    if item.get("project_id") or item.get("crew_id"):
        return None
    return {"rule": "payroll_without_assignment", "severity": "medium", "entity_id": item.get("employee_id"), "title": "Colaborador en planilla sin asignación", "reading": "No hay proyecto ni cuadrilla vinculada; confirmar capacidad ociosa o novedad administrativa."}


def driver_delayed_fronts(driver):
    delayed = _num(driver, "delayed_fronts")
    if delayed < THRESHOLDS["driver_delayed_fronts"]:
        return None
    return {"rule": "driver_delayed_fronts", "severity": "high", "entity_id": driver.get("driver_id"), "title": "Conductor comparte frentes atrasados", "reading": f"Tiene {int(delayed)} frentes atrasados; posible cuello de botella logístico."}


def material_overrun(item):
    material = _pct(_num(item, "material_percent"))
    progress = _pct(_num(item, "progress_percent"))
    if material - progress < THRESHOLDS["material_advance_gap_pp"]:
        return None
    return {"rule": "material_overrun", "severity": "medium", "entity_id": item.get("phase_id"), "title": "Consumo de insumos supera el avance", "reading": f"Consumo {material:.1f}% frente a avance {progress:.1f}%; revisar desperdicio o cubicación."}


def crew_performance_drop(item):
    current = _num(item, "current_score")
    prior = _num(item, "prior_score")
    if prior <= 0 or prior - current < THRESHOLDS["crew_performance_drop_pp"]:
        return None
    return {"rule": "crew_performance_drop", "severity": "medium", "entity_id": item.get("crew_id"), "title": "Caída grupal de desempeño", "reading": f"La cuadrilla bajó {prior - current:.1f} puntos; revisar liderazgo, carga y condiciones de campo."}


def build_sig_report(dataset):
    findings = []
    for rule, key in ((labor_without_progress, "projects"), (phase_gap, "phases"), (payroll_without_assignment, "payroll"), (driver_delayed_fronts, "drivers"), (material_overrun, "materials"), (crew_performance_drop, "crews")):
        for row in dataset.get(key, ()):
            finding = rule(row)
            if finding:
                findings.append(finding)
    if not findings:
        findings.append({"rule": "normal", "severity": "info", "entity_id": None, "title": "Operación sin desviaciones detectadas", "reading": "No se encontraron brechas con los datos disponibles y los umbrales configurados."})
    return {"findings": findings[:20], "thresholds": dict(THRESHOLDS)}
