"""Motor de carga masiva (Excel .xlsx y CSV) con validación previa y ejecución transaccional."""
import csv
from io import BytesIO, StringIO
import unicodedata

from django.db import transaction
from openpyxl import Workbook, load_workbook

from api.obd2 import actualizar_sensor_desde_lectura, calcular_nivel, estado_por_nivel, unidad_de
from core.auth import cifrar_contrasena
from core.consultas import igual_mysql, placa_duplicada
from core.models import Cliente, Lectura, Vehiculo
from core.normalizacion import normalizar_modelo, normalizar_placa, normalizar_tipo_placa
from core.sensores_defecto import crear_sensores_por_defecto
from core.utilidades import ahora
from core.validaciones import validar_largos, validar_persona, validar_vehiculo

TIPOS_CARGA = {
    "integral": {
        "titulo": "Flota Integral (Clientes + Vehículos + Sensores OBD2)",
        "columnas": [
            "nombre", "apellido", "correo", "telefono", "contrasena",
            "nombre_vehiculo", "marca", "modelo", "color", "placa", "tipo_placa", "elm_mac",
        ],
        "ejemplo": [
            "Carlos", "Ramírez", "carlos.ramirez@ejemplo.com", "3001234567", "Clave123*",
            "Mazda 3 Touring", "Mazda", "2022", "Rojo", "MZD123", "particular", "",
        ],
    },
    "clientes": {
        "titulo": "Solo Clientes",
        "columnas": ["nombre", "apellido", "correo", "telefono", "contrasena", "estado"],
        "ejemplo": ["Laura", "Gómez", "laura.gomez@ejemplo.com", "3109876543", "Clave123*", "activo"],
    },
    "vehiculos": {
        "titulo": "Solo Vehículos (asociados a cliente existente)",
        "columnas": ["correo_cliente", "nombre_vehiculo", "marca", "modelo", "color", "placa", "tipo_placa", "elm_mac"],
        "ejemplo": ["carlos.ramirez@ejemplo.com", "Tracker Turbo", "Chevrolet", "2023", "Negro", "TRK456", "particular", ""],
    },
    "lecturas": {
        "titulo": "Lecturas OBD2 (actualiza historial y nivel del sensor)",
        "columnas": ["placa", "nombre_sensor", "tipo_sensor", "valor", "unidad"],
        "ejemplo": ["MZD123", "Temperatura refrigerante", "TEMP", "92", "°C"],
    },
}


def _normalizar_encabezado(texto: str | None) -> str:
    """Convierte encabezados como 'Correo Electrónico' o 'Nombre Vehículo' en clave snake_case sin tildes."""
    if texto is None:
        return ""
    sin_tilde = "".join(
        c for c in unicodedata.normalize("NFD", str(texto).strip().lower())
        if unicodedata.category(c) != "Mn"
    )
    limpio = sin_tilde.replace("-", "_").replace(" ", "_")
    alias = {
        "nombre_cliente": "nombre",
        "apellido_cliente": "apellido",
        "email": "correo",
        "correo_electronico": "correo",
        "celular": "telefono",
        "whatsapp": "telefono",
        "clave": "contrasena",
        "password": "contrasena",
        "vehiculo": "nombre_vehiculo",
        "anio": "modelo",
        "año": "modelo",
        "tipo": "tipo_placa",
        "mac": "elm_mac",
        "sensor": "nombre_sensor",
        "tipo_de_sensor": "tipo_sensor",
    }
    return alias.get(limpio, limpio)


def generar_plantilla_carga_masiva(tipo: str, formato: str = "xlsx") -> tuple[bytes, str, str]:
    """Genera un archivo de plantilla (.xlsx o .csv) listo para diligenciar."""
    cfg = TIPOS_CARGA.get(tipo, TIPOS_CARGA["integral"])
    cols = cfg["columnas"]
    ejemplo = cfg["ejemplo"]

    if formato == "csv":
        salida = StringIO()
        writer = csv.writer(salida, lineterminator="\r\n")
        writer.writerow(cols)
        writer.writerow(ejemplo)
        contenido = ("\ufeff" + salida.getvalue()).encode("utf-8")
        return contenido, "text/csv; charset=UTF-8", f"plantilla-{tipo}-autosen.csv"

    libro = Workbook()
    hoja = libro.active
    hoja.title = "Datos"
    hoja.append(cols)
    hoja.append(ejemplo)
    buf = BytesIO()
    libro.save(buf)
    return (
        buf.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        f"plantilla-{tipo}-autosen.xlsx",
    )


def leer_archivo_tabular(archivo) -> tuple[list[dict], str | None]:
    """Lee un archivo .xlsx o .csv subido y devuelve (lista_de_filas_dict, mensaje_error)."""
    nombre = (getattr(archivo, "name", "") or "").lower()
    raw = archivo.read()
    if not raw:
        return [], "El archivo está vacío."

    filas_raw: list[list] = []
    if nombre.endswith(".xlsx") or nombre.endswith(".xlsm"):
        try:
            libro = load_workbook(BytesIO(raw), read_only=True, data_only=True)
            hoja = libro.active
            for row in hoja.iter_rows(values_only=True):
                if any(v is not None and str(v).strip() != "" for v in row):
                    filas_raw.append(list(row))
        except Exception as exc:
            return [], f"No se pudo leer el archivo Excel: {exc}"
    elif nombre.endswith(".csv") or nombre.endswith(".txt"):
        texto = None
        for enc in ("utf-8-sig", "utf-8", "latin-1"):
            try:
                texto = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if texto is None:
            return [], "No se pudo decodificar el CSV (usa UTF-8)."
        muestra = texto[:2048]
        delimitador = ";" if muestra.count(";") > muestra.count(",") else ","
        reader = csv.reader(StringIO(texto), delimiter=delimitador)
        for row in reader:
            if any(str(v).strip() != "" for v in row):
                filas_raw.append(row)
    else:
        return [], "Formato no compatible. Sube un archivo Excel (.xlsx) o CSV (.csv)."

    if len(filas_raw) < 2:
        return [], "El archivo debe incluir la fila de encabezados y al menos una fila de datos."

    encabezados = [_normalizar_encabezado(h) for h in filas_raw[0]]
    filas: list[dict] = []
    for idx, valores in enumerate(filas_raw[1:], start=2):
        registro = {"_fila": idx}
        for pos, clave in enumerate(encabezados):
            if not clave:
                continue
            val = valores[pos] if pos < len(valores) else ""
            if isinstance(val, float) and val.is_integer():
                val_str = str(int(val))
            else:
                val_str = "" if val is None else str(val).strip()
            registro[clave] = val_str
        filas.append(registro)
    return filas, None


def _validar_cliente_fila(fila: dict, correos_archivo: set[str]) -> tuple[str | None, bool]:
    """Valida campos de cliente; devuelve (error, ya_existe_en_bd)."""
    nombre = fila.get("nombre", "").strip()
    apellido = fila.get("apellido", "").strip()
    correo = fila.get("correo", "").strip()
    telefono = fila.get("telefono", "").strip()
    contrasena = fila.get("contrasena", "")

    existe_bd = bool(correo) and igual_mysql(Cliente.objects.all(), "correo", correo).exists()
    if existe_bd or (correo and correo.lower() in correos_archivo):
        return None, True

    error = validar_persona([nombre, apellido], correo, contrasena) or validar_largos(
        Cliente, {"nombre_cliente": nombre, "apellido_cliente": apellido, "correo": correo, "telefono": telefono}
    )
    return error, False


def _validar_vehiculo_fila(fila: dict, placas_archivo: set[str]) -> str | None:
    nombre_v = fila.get("nombre_vehiculo", "").strip()
    marca = fila.get("marca", "").strip()
    modelo = fila.get("modelo", "").strip()
    color = fila.get("color", "").strip()
    placa = normalizar_placa(fila.get("placa", ""))
    tipo_placa = fila.get("tipo_placa", "")
    elm_mac = fila.get("elm_mac", "").strip()

    error = validar_vehiculo(nombre_v, marca, modelo, color, placa, tipo_placa) or validar_largos(
        Vehiculo, {"nombre_vehiculo": nombre_v, "marca": marca, "color": color, "elm_mac": elm_mac or None}
    )
    if error:
        return error
    if placa in placas_archivo or placa_duplicada(placa):
        return f"La placa {placa} ya existe."
    return None


def analizar_carga_masiva(tipo: str, filas: list[dict]) -> dict:
    """Valida todas las filas sin modificar la base de datos y genera el resumen para vista previa."""
    detalle_filas = []
    validas = 0
    errores = 0
    correos_vistos: set[str] = set()
    placas_vistas: set[str] = set()

    for fila in filas:
        num = fila.get("_fila", 0)
        error = None
        accion_prevista = "Crear"

        if tipo == "clientes":
            err_c, ya_existe = _validar_cliente_fila(fila, correos_vistos)
            if err_c:
                error = err_c
            elif ya_existe:
                error = f"El correo {fila.get('correo', '').strip()} ya está registrado."
            else:
                correos_vistos.add(fila.get("correo", "").strip().lower())
            resumen = f"{fila.get('nombre', '')} {fila.get('apellido', '')} ({fila.get('correo', '')})".strip()

        elif tipo == "vehiculos":
            correo_cli = fila.get("correo_cliente", "").strip() or fila.get("correo", "").strip()
            if not correo_cli:
                error = "Falta correo_cliente."
            elif not igual_mysql(Cliente.objects.all(), "correo", correo_cli).exists():
                error = f"No existe un cliente con correo '{correo_cli}'."
            else:
                error = _validar_vehiculo_fila(fila, placas_vistas)
                if error is None:
                    placas_vistas.add(normalizar_placa(fila.get("placa", "")))
            resumen = f"{fila.get('nombre_vehiculo', '')} ({normalizar_placa(fila.get('placa', ''))}) -> {correo_cli}"

        elif tipo == "integral":
            err_c, ya_existe_cli = _validar_cliente_fila(fila, correos_vistos)
            if err_c:
                error = err_c
            else:
                error = _validar_vehiculo_fila(fila, placas_vistas)
                if error is None:
                    correo_norm = fila.get("correo", "").strip().lower()
                    if correo_norm:
                        correos_vistos.add(correo_norm)
                    placas_vistas.add(normalizar_placa(fila.get("placa", "")))
                    accion_prevista = "Asociar vehículo a cliente existente" if ya_existe_cli else "Crear cliente + vehículo + 4 sensores"
            resumen = f"{fila.get('correo', '')} | {fila.get('nombre_vehiculo', '')} ({normalizar_placa(fila.get('placa', ''))})"

        elif tipo == "lecturas":
            placa = normalizar_placa(fila.get("placa", ""))
            nombre_s = fila.get("nombre_sensor", "").strip()
            tipo_s = fila.get("tipo_sensor", "").strip().upper()
            valor_raw = fila.get("valor", "").strip()
            if not placa or not nombre_s or not tipo_s or not valor_raw:
                error = "Faltan columnas obligatorias (placa, nombre_sensor, tipo_sensor, valor)."
            elif not igual_mysql(Vehiculo.objects.all(), "placa", placa).exists():
                error = f"No existe un vehículo con placa '{placa}'."
            else:
                try:
                    float(valor_raw)
                except ValueError:
                    error = f"Valor numérico inválido: '{valor_raw}'."
            accion_prevista = "Registrar lectura y actualizar sensor"
            resumen = f"{placa} · {nombre_s} ({tipo_s}) = {valor_raw}"
        else:
            error = "Tipo de carga masiva no válido."
            resumen = "-"

        if error:
            errores += 1
        else:
            validas += 1

        detalle_filas.append({
            "fila": num,
            "valida": error is None,
            "estado": "VÁLIDA" if error is None else "ERROR",
            "accion": accion_prevista if error is None else "-",
            "detalle": error or "Lista para importar",
            "resumen": resumen,
        })

    return {
        "tipo": tipo,
        "total": len(filas),
        "validas": validas,
        "errores": errores,
        "detalle_filas": detalle_filas,
    }


def ejecutar_carga_masiva(tipo: str, filas: list[dict], omitir_errores: bool = True) -> dict:
    """Importa las filas válidas dentro de una transacción atómica y devuelve estadísticas reales."""
    analisis = analizar_carga_masiva(tipo, filas)
    if not omitir_errores and analisis["errores"] > 0:
        return {
            **analisis,
            "importado": False,
            "creados_clientes": 0,
            "creados_vehiculos": 0,
            "creados_sensores": 0,
            "creados_lecturas": 0,
        }

    creados_clientes = 0
    creados_vehiculos = 0
    creados_sensores = 0
    creados_lecturas = 0
    estados_por_fila = {item["fila"]: item for item in analisis["detalle_filas"]}

    with transaction.atomic():
        for fila in filas:
            info = estados_por_fila.get(fila.get("_fila", 0))
            if not info or not info["valida"]:
                continue

            if tipo == "clientes":
                estado_cli = (fila.get("estado", "").strip().lower() or "activo")
                if estado_cli not in ("activo", "bloqueado"):
                    estado_cli = "activo"
                Cliente.objects.create(
                    nombre_cliente=fila.get("nombre", "").strip(),
                    apellido_cliente=fila.get("apellido", "").strip(),
                    correo=fila.get("correo", "").strip(),
                    telefono=fila.get("telefono", "").strip(),
                    contrasena=cifrar_contrasena(fila.get("contrasena", "")),
                    estado=estado_cli,
                )
                creados_clientes += 1

            elif tipo == "vehiculos":
                correo_cli = fila.get("correo_cliente", "").strip() or fila.get("correo", "").strip()
                cliente = igual_mysql(Cliente.objects.all(), "correo", correo_cli).first()
                if cliente is None:
                    continue
                veh = Vehiculo.objects.create(
                    cliente=cliente,
                    nombre_vehiculo=fila.get("nombre_vehiculo", "").strip(),
                    marca=fila.get("marca", "").strip(),
                    modelo=normalizar_modelo(fila.get("modelo", "").strip()),
                    color=fila.get("color", "").strip(),
                    placa=normalizar_placa(fila.get("placa", "")),
                    tipo_placa=normalizar_tipo_placa(fila.get("tipo_placa", "")),
                    elm_mac=fila.get("elm_mac", "").strip() or None,
                )
                crear_sensores_por_defecto(veh)
                creados_vehiculos += 1
                creados_sensores += 4

            elif tipo == "integral":
                correo = fila.get("correo", "").strip()
                cliente = igual_mysql(Cliente.objects.all(), "correo", correo).first()
                if cliente is None:
                    cliente = Cliente.objects.create(
                        nombre_cliente=fila.get("nombre", "").strip(),
                        apellido_cliente=fila.get("apellido", "").strip(),
                        correo=correo,
                        telefono=fila.get("telefono", "").strip(),
                        contrasena=cifrar_contrasena(fila.get("contrasena", "")),
                        estado="activo",
                    )
                    creados_clientes += 1
                veh = Vehiculo.objects.create(
                    cliente=cliente,
                    nombre_vehiculo=fila.get("nombre_vehiculo", "").strip(),
                    marca=fila.get("marca", "").strip(),
                    modelo=normalizar_modelo(fila.get("modelo", "").strip()),
                    color=fila.get("color", "").strip(),
                    placa=normalizar_placa(fila.get("placa", "")),
                    tipo_placa=normalizar_tipo_placa(fila.get("tipo_placa", "")),
                    elm_mac=fila.get("elm_mac", "").strip() or None,
                )
                crear_sensores_por_defecto(veh)
                creados_vehiculos += 1
                creados_sensores += 4

            elif tipo == "lecturas":
                placa = normalizar_placa(fila.get("placa", ""))
                veh = igual_mysql(Vehiculo.objects.all(), "placa", placa).first()
                if veh is None:
                    continue
                nombre_s = fila.get("nombre_sensor", "").strip()
                tipo_s = fila.get("tipo_sensor", "").strip().upper()
                valor = float(fila.get("valor", "0").strip())
                unidad = fila.get("unidad", "").strip() or unidad_de(tipo_s)
                nivel = calcular_nivel(tipo_s, valor)
                Lectura.objects.create(
                    vehiculo=veh,
                    placa_historica=veh.placa,
                    nombre_sensor=nombre_s,
                    tipo_sensor=tipo_s,
                    valor=valor,
                    unidad=unidad,
                    nivel=nivel,
                    estado=estado_por_nivel(nivel),
                    fecha_lectura=ahora(),
                )
                actualizar_sensor_desde_lectura(veh, nombre_s, tipo_s, nivel)
                creados_lecturas += 1

    return {
        **analisis,
        "importado": True,
        "creados_clientes": creados_clientes,
        "creados_vehiculos": creados_vehiculos,
        "creados_sensores": creados_sensores,
        "creados_lecturas": creados_lecturas,
    }
