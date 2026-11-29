"""Vistas de reportes (equivalen a ReporteController y a AdminController.reportes y exportaciones)."""
import time

from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render

from core.auth import admin_requerido
from core.http import metodos
from core.models import Cliente, Sensor, Vehiculo
from core.normalizacion import TIPOS_PLACA
from core.patrones.singleton import UmbralesReporte
from core.utilidades import ahora, redondear_java
from reportes.exportar import csv_reporte, datos_pdf_general, excel_reporte, pdf_cliente, pdf_general
from reportes.filtros import (STRATEGY_FILTRO, nz_nivel, ordenar_sensores, parametros_filtro, vehiculos_con_falla,
                              vehiculos_de)

TIPO_EXCEL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def vehiculos_con_fallas(con_nivel_nulo_como_cero: bool) -> list:
    umbrales = UmbralesReporte.INSTANCIA
    resultado = []
    for v in Vehiculo.objects.select_related("cliente").prefetch_related("sensores"):
        for s in v.sensores.all():
            nivel = nz_nivel(s) if con_nivel_nulo_como_cero else s.nivel
            if nivel is not None and umbrales.es_falla(nivel):
                resultado.append(v)
                break
    return resultado


def _sensores_con_relaciones() -> list:
    """Sensores con su vehículo y cliente en una sola consulta (JOIN), para las tablas de los reportes."""
    return list(Sensor.objects.select_related("vehiculo__cliente"))


@admin_requerido
@metodos("GET")
def reportes(request):
    """Equivale a AdminController.reportes + cargarDatosReportes."""
    clientes = list(Cliente.objects.prefetch_related("vehiculos"))
    sensores = _sensores_con_relaciones()
    umbrales = UmbralesReporte.INSTANCIA
    marcas = Vehiculo.objects.values_list("marca", flat=True)
    contexto = {
        "clientes": clientes,
        "todosSensores": sensores,
        "clientesBloqueados": [c for c in clientes if c.estado == "bloqueado"],
        "vehiculosConFallas": vehiculos_con_fallas(con_nivel_nulo_como_cero=False),
        "totalClientes": len(clientes),
        "totalVehiculos": Vehiculo.objects.count(),
        "totalSensores": len(sensores),
        "totalFallas": sum(1 for s in sensores if s.nivel is not None and umbrales.es_falla(s.nivel)),
        "totalAdvertencias": sum(1 for s in sensores if s.nivel is not None and umbrales.es_advertencia(s.nivel)),
        # Valores por defecto de los filtros del formulario
        "q": "", "estadoCliente": "", "estadoSensor": "", "tipoSensor": "", "marca": "", "tipoPlaca": "",
        "nivelMin": None, "nivelMax": None, "ordenarPor": "",
        "tiposSensor": sorted({s.tipo_sensor for s in sensores if s.tipo_sensor and s.tipo_sensor.strip()}),
        "marcas": sorted({m for m in marcas if m and m.strip()}),
        "tiposPlaca": list(TIPOS_PLACA),
    }
    return render(request, "admin/reportes.html", contexto)


@admin_requerido
@metodos("GET")
def reportes_filtrado(request):
    """Equivale a ReporteController.listaReportes (con el filtro de tipo de placa aplicado, F5)."""
    filtros = parametros_filtro(request)
    # Misma selección que el Excel y el PDF (F5); los totales cuentan solo lo filtrado (lote A).
    clientes, seleccion = datos_pdf_general(filtros)
    sensores = ordenar_sensores(seleccion, filtros["ordenarPor"])
    umbrales = UmbralesReporte.INSTANCIA
    vehiculos = vehiculos_de(Vehiculo.objects.select_related("cliente"), clientes)
    contexto = {
        "clientes": clientes,
        "todosSensores": sensores,
        "clientesBloqueados": [c for c in clientes if c.estado == "bloqueado"],
        "vehiculosConFallas": vehiculos_con_falla(vehiculos, sensores),
        "totalClientes": len(clientes),
        "totalVehiculos": len(vehiculos),
        "totalSensores": len(sensores),
        "totalFallas": sum(1 for s in sensores if umbrales.es_falla(nz_nivel(s))),
        "totalAdvertencias": sum(1 for s in sensores if umbrales.es_advertencia(nz_nivel(s))),
        **filtros,
        # Orden de aparición (LinkedHashSet en Java), a diferencia de /admin/reportes que los ordena.
        "tiposSensor": list(dict.fromkeys(
            t for t in Sensor.objects.values_list("tipo_sensor", flat=True) if t is not None)),
        "marcas": list(dict.fromkeys(m for m in Vehiculo.objects.values_list("marca", flat=True) if m is not None)),
        "tiposPlaca": list(TIPOS_PLACA),
    }
    return render(request, "admin/reportes.html", contexto)


@admin_requerido
@metodos("GET")
def reporte_general(request):
    """Equivale a ReporteController.reporteGeneral (informe imprimible)."""
    vehiculos = list(Vehiculo.objects.select_related("cliente"))
    sensores = _sensores_con_relaciones()
    conteo = {"optimo": 0, "advertencia": 0, "falla": 0}
    for s in sensores:
        conteo[STRATEGY_FILTRO.clasificar(s.nivel)] += 1
    umbrales = UmbralesReporte.INSTANCIA
    alertas = [s for s in sensores if umbrales.es_advertencia(nz_nivel(s)) or umbrales.es_falla(nz_nivel(s))]
    total = len(sensores)
    contexto = {
        "vehiculos": vehiculos,
        "sensores": sensores,
        "alertas": alertas,
        "totalVehiculos": len(vehiculos),
        "totalSensores": total,
        "saludFlota": 100 if total == 0 else redondear_java(conteo["optimo"] * 100.0 / total),
        "sensoresOptimos": conteo["optimo"],
        "sensoresAdvertencia": conteo["advertencia"],
        "sensoresFalla": conteo["falla"],
        "fechaGeneracion": ahora(),
        "adminNombre": "Administrador",
        "reporteId": f"RPT-{int(time.time() * 1000)}",
    }
    return render(request, "admin/reportes-pdf.html", contexto)


@admin_requerido
@metodos("GET")
def reporte_cliente(request, cliente_id):
    """Equivale a ReporteController.reporteCliente (informe imprimible por cliente)."""
    cliente = get_object_or_404(Cliente, pk=cliente_id)
    contexto = {
        "cliente": cliente,
        "vehiculos": list(Vehiculo.objects.filter(cliente_id=cliente_id).prefetch_related("sensores")),
        "fechaGeneracion": ahora(),
        "adminNombre": "Administrador",
        "reporteId": f"RPT-{int(time.time() * 1000)}",
    }
    return render(request, "admin/reporte-cliente-pdf.html", contexto)


# ---------------------------------------------------------------------------
# Exportaciones
# ---------------------------------------------------------------------------
def _descarga(contenido, tipo_contenido: str, archivo: str) -> HttpResponse:
    respuesta = HttpResponse(contenido, content_type=tipo_contenido)
    respuesta["Content-Disposition"] = f"attachment; filename={archivo}"
    return respuesta


@admin_requerido
@metodos("GET")
def exportar_csv(request, tipo):
    """Equivale a AdminController.exportarCsv (tipos: clientes, sensores, fallas, bloqueados)."""
    return _descarga(csv_reporte(tipo).encode("utf-8"), "text/csv; charset=UTF-8", f"reporte-{tipo}.csv")


@admin_requerido
@metodos("GET")
def exportar_excel(request):
    """Equivale a ReporteController.exportarExcel, con el filtro de tipo de placa (F5)."""
    filtros = parametros_filtro(request)
    clientes, sensores = datos_pdf_general(filtros)
    return _descarga(excel_reporte(clientes, sensores), TIPO_EXCEL, "reporte-autosen.xlsx")


@admin_requerido
@metodos("GET")
def exportar_pdf(request):
    """Equivale a AdminController.exportarPdfCompleto, aplicando también búsqueda, marca y tipo de placa (F5)."""
    clientes, sensores = datos_pdf_general(parametros_filtro(request))
    return _descarga(pdf_general(clientes, sensores), "application/pdf", "reporte-autosen.pdf")


@admin_requerido
@metodos("GET")
def exportar_pdf_cliente(request, id):
    """Equivale a AdminController.exportarPdfCliente."""
    cliente = get_object_or_404(Cliente, pk=id)
    return _descarga(pdf_cliente(cliente), "application/pdf", f"reporte-{cliente.nombre_cliente.lower()}.pdf")
