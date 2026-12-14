"""Vistas del panel de administración (equivalen a AdminController)."""
from datetime import datetime
import html

from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render

from core.auditoria import auditar_autenticacion, registrar_auditoria
from core.auth import (admin_actual, admin_requerido, cerrar_sesion_admin, cifrar_contrasena,
                       gestion_admin_requerido, iniciar_sesion_admin, superadmin_requerido,
                       verificar_contrasena)
from core.carga_masiva import (TIPOS_CARGA, analizar_carga_masiva, ejecutar_carga_masiva,
                               generar_plantilla_carga_masiva, leer_archivo_tabular)
from core.consultas import igual_mysql, placa_duplicada
from core.http import metodos, parametro
from core.models import Alerta, Cliente, NotificacionEnviada, RegistroAuditoria, Sensor, Usuario, Vehiculo
from core.normalizacion import (normalizar_modelo, normalizar_placa, normalizar_telefono_whatsapp,
                                normalizar_tipo_placa)
from core.notificaciones import reintentar_notificacion
from core.patrones.singleton import UmbralesReporte
from core.servicios_externos import (enviar_email, enviar_telegram, enviar_whatsapp, listar_chats_telegram,
                                     whatsapp_configurado)
from core.utilidades import ahora
from core.validaciones import validar_largos, validar_persona, validar_vehiculo

PLACA_DUPLICADA = "Ya existe un vehículo registrado con esa placa."


# ---------------------------------------------------------------------------
# Login (formLogin de la cadena de seguridad de /admin/**)
# ---------------------------------------------------------------------------
@metodos("GET", "POST")
def login(request):
    """Equivale a AdminController.loginPage + formLogin de Spring (AdminUserDetailsService)."""
    if request.method != "POST":
        return render(request, "admin/login.html")
    correo = request.POST.get("correo", "").strip()
    contrasena = request.POST.get("contrasena", "")
    usuario = igual_mysql(Usuario.objects.all(), "correo", correo).first()
    if usuario is None or not verificar_contrasena(contrasena, usuario.contrasena):
        auditar_autenticacion(request, correo, exito=False, usuario=usuario)
        return redirect("/admin/login?error")
    iniciar_sesion_admin(request, usuario)
    auditar_autenticacion(request, usuario.correo, exito=True, usuario=usuario)
    return redirect("/admin")


def logout(request):
    """Equivale al logout de Spring en /admin/logout y audita el cierre de sesión."""
    usuario = admin_actual(request)
    if usuario is not None:
        registrar_auditoria(
            request,
            "LOGOUT",
            "SESION",
            usuario.id_usuario,
            f"Cierre de sesión como {usuario.rol} ({usuario.correo})",
            usuario=usuario,
        )
    cerrar_sesion_admin(request)
    return redirect("/admin/login")


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------
def cargar_totales(contexto: dict, sensores: list | None = None) -> None:
    """Equivale a AdminController.cargarTotales. Reutiliza las listas ya cargadas en contexto para ahorrar consultas."""
    if sensores is None:
        sensores = contexto.get("sensores") if "sensores" in contexto else list(
            Sensor.objects.select_related("vehiculo__cliente")
        )
    umbrales = UmbralesReporte.INSTANCIA
    total_fallas = sum(1 for s in sensores if s.nivel is not None and umbrales.es_falla(s.nivel))
    total_advertencias = sum(1 for s in sensores if s.nivel is not None and umbrales.es_advertencia(s.nivel))
    usuarios = contexto["usuarios"] if "usuarios" in contexto else list(Usuario.objects.all())
    superadmins_count = sum(1 for u in usuarios if u.rol and "SUPER" in u.rol.upper())
    soporte_count = sum(1 for u in usuarios if u.rol and "SOPORTE" in u.rol.upper())
    admins_count = len(usuarios) - superadmins_count - soporte_count
    sensores_atencion = [s for s in sensores if s.nivel is not None and s.nivel >= 40]
    sensores_atencion.sort(key=lambda s: s.nivel or 0, reverse=True)
    contexto.update({
        "totalClientes": len(contexto["clientes"]) if "clientes" in contexto else Cliente.objects.count(),
        "totalVehiculos": len(contexto["vehiculos"]) if "vehiculos" in contexto else Vehiculo.objects.count(),
        "totalSensores": len(sensores),
        "totalUsuarios": len(usuarios),
        "superadminsCount": superadmins_count,
        "adminsCount": admins_count,
        "soporteCount": soporte_count,
        "totalFallas": total_fallas,
        "totalAdvertencias": total_advertencias,
        "sensoresOk": len(sensores) - total_fallas - total_advertencias,
        "sensoresAtencion": sensores_atencion,
        "totalAuditorias": RegistroAuditoria.objects.count(),
        "totalNotificaciones": NotificacionEnviada.objects.count(),
        "ultimasAuditorias": list(RegistroAuditoria.objects.select_related("usuario")[:6]),
        "ultimasNotificaciones": list(NotificacionEnviada.objects.select_related("alerta")[:6]),
    })


@admin_requerido
@metodos("GET")
def index(request):
    """Equivale a AdminController.index. select_related/prefetch_related evitan las consultas N+1 de la plantilla
    (c.vehiculos.count, v.cliente, v.sensores.count y s.vehiculo)."""
    sensores = list(Sensor.objects.select_related("vehiculo__cliente"))
    contexto = {
        "clientes": list(Cliente.objects.prefetch_related("vehiculos")),
        "vehiculos": list(Vehiculo.objects.select_related("cliente").prefetch_related("sensores")),
        "sensores": sensores,
        "usuarios": list(Usuario.objects.all()),
    }
    cargar_totales(contexto, sensores)
    return render(request, "admin/dashboard.html", contexto)


@admin_requerido
@metodos("GET")
def nosotros(request):
    """Equivale a AdminController.nosotrosPage."""
    return render(request, "paginas/nosotros.html")


# ---------------------------------------------------------------------------
# Clientes
# ---------------------------------------------------------------------------
def contrasena_nueva(contrasena: str | None) -> str | None:
    """Al editar, una contraseña vacía o solo con espacios conserva la actual."""
    return None if contrasena is None or contrasena.strip() == "" else contrasena


@gestion_admin_requerido
@metodos("POST")
def cliente_estado(request, id):
    """Equivale a AdminController.cambiarEstado."""
    cliente = get_object_or_404(Cliente, pk=id)
    cliente.estado = "bloqueado" if cliente.estado == "activo" else "activo"
    cliente.save()
    registrar_auditoria(request, "BLOQUEAR" if cliente.estado == "bloqueado" else "ACTIVAR", "CLIENTE", cliente.id_cliente,
                        f"Estado del cliente '{cliente.nombre_cliente} {cliente.apellido_cliente}' cambiado a {cliente.estado}")
    return redirect("/admin")


@admin_requerido
@metodos("GET")
def cliente_nuevo(request):
    """Equivale a AdminController.nuevoCliente."""
    return render(request, "admin/crear-cliente.html", {"error": ""})


@admin_requerido
@metodos("POST")
def cliente_crear(request):
    """Equivale a AdminController.crearCliente, con las validaciones comunes (lote A)."""
    nombre = parametro(request, "nombre").strip()
    apellido = parametro(request, "apellido").strip()
    correo = parametro(request, "correo").strip()
    telefono = parametro(request, "telefono", requerido=False)
    contrasena = parametro(request, "contrasena")
    error = validar_persona([nombre, apellido], correo, contrasena) or validar_largos(
        Cliente, {"nombre_cliente": nombre, "apellido_cliente": apellido, "correo": correo})
    if error is None and igual_mysql(Cliente.objects.all(), "correo", correo).exists():
        error = "Ya existe un cliente con ese correo."
    if error:
        return render(request, "admin/crear-cliente.html", {"error": error})
    c = Cliente.objects.create(
        nombre_cliente=nombre,
        apellido_cliente=apellido,
        correo=correo,
        telefono=telefono.strip() if telefono else "",
        contrasena=cifrar_contrasena(contrasena),
        estado="activo",
    )
    registrar_auditoria(request, "CREAR", "CLIENTE", c.id_cliente,
                        f"Cliente '{nombre} {apellido}' creado ({correo})")
    return redirect("/admin")


@gestion_admin_requerido
@metodos("POST")
def cliente_eliminar(request, id):
    """Equivale a AdminController.eliminarCliente: borra sus vehículos (y sensores) y luego al cliente (F3)."""
    cliente = Cliente.objects.filter(pk=id).first()
    nombre_c = f"{cliente.nombre_cliente} {cliente.apellido_cliente}" if cliente else f"ID {id}"
    for vehiculo in Vehiculo.objects.filter(cliente_id=id):
        vehiculo.delete()
    Cliente.objects.filter(pk=id).delete()
    registrar_auditoria(request, "ELIMINAR", "CLIENTE", id,
                        f"Cliente '{nombre_c}' y sus vehículos asociados fueron eliminados")
    return redirect("/admin")


@admin_requerido
@metodos("GET", "POST")
def cliente_editar(request, id):
    """Equivale a AdminController.showEditarCliente / editarCliente, con las validaciones comunes (lote A)."""
    if request.method != "POST":
        cliente = get_object_or_404(Cliente, pk=id)
        return render(request, "admin/editar-cliente.html", {"cliente": cliente, "error": ""})
    nombre = parametro(request, "nombre").strip()
    apellido = parametro(request, "apellido").strip()
    correo = parametro(request, "correo").strip()
    telefono = parametro(request, "telefono", requerido=False)
    contrasena = contrasena_nueva(parametro(request, "contrasena", requerido=False))
    cliente = get_object_or_404(Cliente, pk=id)
    error = validar_persona([nombre, apellido], correo, contrasena, contrasena_obligatoria=False) or validar_largos(
        Cliente, {"nombre_cliente": nombre, "apellido_cliente": apellido, "correo": correo})
    if error is None and igual_mysql(Cliente.objects.exclude(pk=cliente.pk), "correo", correo).exists():
        error = "Ya existe un cliente con ese correo."
    if error:
        return render(request, "admin/editar-cliente.html", {"cliente": cliente, "error": error})

    cliente.nombre_cliente = nombre
    cliente.apellido_cliente = apellido
    cliente.correo = correo
    cliente.telefono = telefono.strip() if telefono else ""
    if contrasena is not None:
        cliente.contrasena = cifrar_contrasena(contrasena)
    cliente.save()
    registrar_auditoria(request, "EDITAR", "CLIENTE", cliente.id_cliente,
                        f"Datos del cliente '{nombre} {apellido}' actualizados")
    return redirect("/admin")


# ---------------------------------------------------------------------------
# Vehículos
# ---------------------------------------------------------------------------
def opcional(texto: str | None) -> str | None:
    """"campo == null || campo.isBlank() ? null : campo.trim()" de Java."""
    return None if texto is None or texto.strip() == "" else texto.strip()


@gestion_admin_requerido
@metodos("POST")
def vehiculo_eliminar(request, id):
    """Equivale a AdminController.eliminarVehiculo: sensores en cascada, lecturas conservadas (F3)."""
    v = Vehiculo.objects.filter(pk=id).first()
    info_v = f"{v.nombre_vehiculo} ({v.placa})" if v else f"ID {id}"
    Vehiculo.objects.filter(pk=id).delete()
    registrar_auditoria(request, "ELIMINAR", "VEHICULO", id,
                        f"Vehículo '{info_v}' y sus sensores asociados fueron eliminados")
    return redirect("/admin")


@admin_requerido
@metodos("GET")
def vehiculo_nuevo(request):
    """Equivale a AdminController.nuevoVehiculo."""
    return render(request, "admin/crear-vehiculo.html", {"clientes": list(Cliente.objects.all()), "error": ""})


@admin_requerido
@metodos("POST")
def vehiculo_crear(request):
    """Equivale a AdminController.crearVehiculo, con las validaciones comunes (lote A).
    Desde el panel no se crean sensores por defecto."""
    cliente_id = parametro(request, "clienteId", int)
    nombre_vehiculo = parametro(request, "nombreVehiculo").strip()
    marca = parametro(request, "marca").strip()
    modelo = (parametro(request, "modelo", requerido=False) or "").strip()
    color = parametro(request, "color").strip()
    placa = normalizar_placa(parametro(request, "placa"))
    tipo_placa = parametro(request, "tipoPlaca")
    elm_mac = parametro(request, "elmMac", requerido=False)

    error = validar_vehiculo(nombre_vehiculo, marca, modelo, color, placa, tipo_placa) or validar_largos(
        Vehiculo, {"nombre_vehiculo": nombre_vehiculo, "marca": marca, "color": color, "elm_mac": opcional(elm_mac)})
    if error is None and placa_duplicada(placa):
        error = PLACA_DUPLICADA
    cliente = Cliente.objects.filter(pk=cliente_id).first()
    if error is None and cliente is None:
        error = "Selecciona un cliente válido."
    if error:
        return render(request, "admin/crear-vehiculo.html", {"clientes": list(Cliente.objects.all()), "error": error})
    v = Vehiculo.objects.create(
        cliente=cliente,
        nombre_vehiculo=nombre_vehiculo,
        marca=marca,
        modelo=normalizar_modelo(modelo),
        color=color,
        placa=placa,
        tipo_placa=normalizar_tipo_placa(tipo_placa),
        elm_mac=opcional(elm_mac),
    )
    registrar_auditoria(request, "CREAR", "VEHICULO", v.id_vehiculo,
                        f"Vehículo '{nombre_vehiculo}' placa {placa} asignado a cliente '{cliente.nombre_cliente}'")
    return redirect("/admin")


@admin_requerido
@metodos("GET", "POST")
def vehiculo_editar(request, id):
    """Equivale a AdminController.showEditarVehiculo / editarVehiculo, con las validaciones comunes (lote A).
    Un modelo vacío conserva el actual."""
    if request.method != "POST":
        vehiculo = get_object_or_404(Vehiculo, pk=id)
        return render(request, "admin/editar-vehiculo.html",
                      {"vehiculo": vehiculo, "clientes": list(Cliente.objects.all()), "error": ""})
    cliente_id = parametro(request, "clienteId", int, requerido=False)
    nombre_vehiculo = parametro(request, "nombreVehiculo").strip()
    marca = parametro(request, "marca").strip()
    modelo = opcional(parametro(request, "modelo", requerido=False))
    color = parametro(request, "color").strip()
    placa = normalizar_placa(parametro(request, "placa"))
    tipo_placa = parametro(request, "tipoPlaca")
    elm_mac = parametro(request, "elmMac", requerido=False)
    vehiculo = get_object_or_404(Vehiculo, pk=id)

    error = validar_vehiculo(nombre_vehiculo, marca, modelo, color, placa, tipo_placa,
                             modelo_obligatorio=False) or validar_largos(
        Vehiculo, {"nombre_vehiculo": nombre_vehiculo, "marca": marca, "color": color, "elm_mac": opcional(elm_mac)})
    if error is None and placa_duplicada(placa, vehiculo):
        error = PLACA_DUPLICADA
    if error:
        return render(request, "admin/editar-vehiculo.html",
                      {"vehiculo": vehiculo, "clientes": list(Cliente.objects.all()), "error": error})

    vehiculo.nombre_vehiculo = nombre_vehiculo
    vehiculo.marca = marca
    if modelo is not None:
        vehiculo.modelo = normalizar_modelo(modelo)
    vehiculo.color = color
    vehiculo.placa = placa
    vehiculo.tipo_placa = normalizar_tipo_placa(tipo_placa)
    vehiculo.elm_mac = opcional(elm_mac)
    if cliente_id is not None and vehiculo.cliente_id != cliente_id:
        nuevo_cliente = Cliente.objects.filter(pk=cliente_id).first()
        if nuevo_cliente is not None:
            vehiculo.cliente = nuevo_cliente
    vehiculo.save()
    registrar_auditoria(request, "EDITAR", "VEHICULO", vehiculo.id_vehiculo,
                        f"Vehículo '{nombre_vehiculo}' placa {placa} modificado")
    return redirect("/admin")


# ---------------------------------------------------------------------------
# Sensores
# ---------------------------------------------------------------------------
def estado_desde_nivel(nivel: int) -> str:
    """Equivale a AdminController.estadoDesdeNivel."""
    if nivel >= 70:
        return "FALLA"
    if nivel >= 40:
        return "ADVERTENCIA"
    return "OK"


@admin_requerido
@metodos("POST")
def sensor_eliminar(request, id):
    """Equivale a AdminController.eliminarSensor."""
    s = Sensor.objects.filter(pk=id).first()
    info_s = s.nombre_sensor if s else f"ID {id}"
    Sensor.objects.filter(pk=id).delete()
    registrar_auditoria(request, "ELIMINAR", "SENSOR", id,
                        f"Sensor '{info_s}' eliminado")
    return redirect("/admin")


@admin_requerido
@metodos("GET")
def sensor_nuevo(request):
    """Equivale a AdminController.nuevoSensor."""
    return render(request, "admin/crear-sensor.html", {"vehiculos": list(Vehiculo.objects.all()), "error": ""})


def _validar_sensor(nombre_sensor, tipo_sensor, nivel, vehiculo_id, tipo_dano):
    """Validaciones comunes de crearSensor/editarSensor: devuelve (mensaje de error, vehículo)."""
    if nombre_sensor.strip() == "" or tipo_sensor.strip() == "" or nivel is None:
        return "Todos los campos obligatorios deben estar completos.", None
    if nivel < 0 or nivel > 100:
        return "El nivel debe estar entre 0 y 100.", None
    largo = validar_largos(Sensor, {"nombre_sensor": nombre_sensor.strip(), "tipo_sensor": tipo_sensor.strip(),
                                    "tipo_dano": opcional(tipo_dano)})
    if largo:
        return largo, None
    vehiculo = Vehiculo.objects.filter(pk=vehiculo_id).first()
    if vehiculo is None:
        return "Selecciona un vehículo válido.", None
    return None, vehiculo


@admin_requerido
@metodos("POST")
def sensor_crear(request):
    """Equivale a AdminController.crearSensor (tipo de daño opcional, F4)."""
    vehiculo_id = parametro(request, "vehiculoId", int)
    nombre_sensor = parametro(request, "nombreSensor")
    tipo_sensor = parametro(request, "tipoSensor")
    nivel = parametro(request, "nivel", int)
    tipo_dano = parametro(request, "tipoDano", requerido=False)
    mensaje, vehiculo = _validar_sensor(nombre_sensor, tipo_sensor, nivel, vehiculo_id, tipo_dano)
    if mensaje:
        return render(request, "admin/crear-sensor.html", {"vehiculos": list(Vehiculo.objects.all()), "error": mensaje})
    s = Sensor.objects.create(
        vehiculo=vehiculo,
        nombre_sensor=nombre_sensor.strip(),
        tipo_sensor=tipo_sensor.strip(),
        nivel=nivel,
        tipo_dano=opcional(tipo_dano),
        estado=estado_desde_nivel(nivel),
    )
    registrar_auditoria(request, "CREAR", "SENSOR", s.id_sensor,
                        f"Sensor '{s.nombre_sensor}' creado para {vehiculo.nombre_vehiculo} ({vehiculo.placa})")
    return redirect("/admin")


@admin_requerido
@metodos("GET", "POST")
def sensor_editar(request, id):
    """Equivale a AdminController.showEditarSensor / editarSensor."""
    if request.method != "POST":
        sensor = get_object_or_404(Sensor, pk=id)
        return render(request, "admin/editar-sensor.html",
                      {"vehiculos": list(Vehiculo.objects.all()), "sensor": sensor, "error": ""})
    vehiculo_id = parametro(request, "vehiculoId", int)
    nombre_sensor = parametro(request, "nombreSensor")
    tipo_sensor = parametro(request, "tipoSensor")
    nivel = parametro(request, "nivel", int)
    tipo_dano = parametro(request, "tipoDano", requerido=False)
    sensor = get_object_or_404(Sensor, pk=id)
    mensaje, vehiculo = _validar_sensor(nombre_sensor, tipo_sensor, nivel, vehiculo_id, tipo_dano)
    if mensaje:
        return render(request, "admin/editar-sensor.html",
                      {"vehiculos": list(Vehiculo.objects.all()), "sensor": sensor, "error": mensaje})
    nivel_previo = sensor.nivel
    sensor.vehiculo = vehiculo
    sensor.nombre_sensor = nombre_sensor.strip()
    sensor.tipo_sensor = tipo_sensor.strip()
    sensor.nivel = nivel
    sensor.tipo_dano = opcional(tipo_dano)
    sensor.estado = estado_desde_nivel(nivel)
    sensor.save()
    if nivel >= 40:
        from api.obd2 import crear_alerta_si_corresponde
        crear_alerta_si_corresponde(
            vehiculo, sensor.nombre_sensor, sensor.tipo_sensor,
            valor=float(nivel), nivel=nivel, sufijo_unidad="%"
        )
    accion = "CALIBRAR" if nivel != nivel_previo else "EDITAR"
    registrar_auditoria(request, accion, "SENSOR", sensor.id_sensor,
                        f"Sensor '{sensor.nombre_sensor}' de {vehiculo.nombre_vehiculo} ({vehiculo.placa}) calibrado a {nivel}% ({sensor.estado})")
    return redirect("/admin")


# ---------------------------------------------------------------------------
# Usuarios administradores
# ---------------------------------------------------------------------------
@superadmin_requerido
@metodos("GET")
def usuario_nuevo(request):
    """Equivale a AdminController.nuevoUsuario."""
    return render(request, "admin/crear-usuario.html", {"error": ""})


@superadmin_requerido
@metodos("POST")
def usuario_crear(request):
    """Equivale a AdminController.crearUsuario (el rol es texto libre, S2), con las validaciones comunes (lote A)."""
    nombre = parametro(request, "nombre").strip()
    correo = parametro(request, "correo").strip()
    contrasena = parametro(request, "contrasena")
    rol = parametro(request, "rol")
    error = validar_persona([nombre], correo, contrasena) or validar_largos(
        Usuario, {"nombre": nombre, "correo": correo, "rol": rol.strip()})
    if error is None and igual_mysql(Usuario.objects.all(), "correo", correo).exists():
        error = "Ya existe un usuario con ese correo."
    if error:
        return render(request, "admin/crear-usuario.html", {"error": error})
    u = Usuario.objects.create(
        nombre=nombre,
        correo=correo,
        contrasena=cifrar_contrasena(contrasena),
        rol="ADMIN" if rol.strip() == "" else rol.strip(),
    )
    registrar_auditoria(request, "CREAR", "USUARIO", u.id_usuario,
                        f"Administrador '{nombre}' creado con rol {u.rol} ({correo})")
    return redirect("/admin")


@superadmin_requerido
@metodos("GET", "POST")
def usuario_editar(request, id):
    """Equivale a AdminController.showEditarUsuario / editarUsuario, con las validaciones comunes (lote A)."""
    if request.method != "POST":
        usuario = get_object_or_404(Usuario, pk=id)
        return render(request, "admin/editar-usuario.html", {"usuario": usuario, "error": ""})
    nombre = parametro(request, "nombre").strip()
    correo = parametro(request, "correo").strip()
    contrasena = contrasena_nueva(parametro(request, "contrasena", requerido=False))
    rol = parametro(request, "rol")
    usuario = get_object_or_404(Usuario, pk=id)
    error = validar_persona([nombre], correo, contrasena, contrasena_obligatoria=False) or validar_largos(
        Usuario, {"nombre": nombre, "correo": correo, "rol": rol.strip()})
    if error is None and igual_mysql(Usuario.objects.exclude(pk=usuario.pk), "correo", correo).exists():
        error = "Ya existe un usuario con ese correo."
    if error:
        return render(request, "admin/editar-usuario.html", {"usuario": usuario, "error": error})

    usuario.nombre = nombre
    usuario.correo = correo
    if contrasena is not None:
        usuario.contrasena = cifrar_contrasena(contrasena)
    usuario.rol = usuario.rol if rol.strip() == "" else rol.strip()
    usuario.save()
    registrar_auditoria(request, "EDITAR", "USUARIO", usuario.id_usuario,
                        f"Administrador '{nombre}' modificado (rol: {usuario.rol})")
    return redirect("/admin")


@superadmin_requerido
@metodos("POST")
def usuario_eliminar(request, id):
    """Equivale a AdminController.eliminarUsuario: no se borra a sí mismo ni al último administrador."""
    total_usuarios = Usuario.objects.count()
    usuario = get_object_or_404(Usuario, pk=id)
    if request.admin_correo.lower() == usuario.correo.lower() or total_usuarios <= 1:
        return redirect("/admin")
    nombre_u = usuario.nombre
    usuario.delete()
    registrar_auditoria(request, "ELIMINAR", "USUARIO", id,
                        f"Administrador '{nombre_u}' eliminado del sistema")
    return redirect("/admin")


# ---------------------------------------------------------------------------
# Auditoría y Notificaciones
# ---------------------------------------------------------------------------
def _parsear_fecha_filtro(valor: str, fin_de_dia: bool = False) -> datetime | None:
    """Convierte 'AAAA-MM-DD' en datetime al inicio o fin del día; devuelve None si no es válida."""
    if not valor:
        return None
    try:
        base = datetime.strptime(valor, "%Y-%m-%d")
    except ValueError:
        return None
    if fin_de_dia:
        return base.replace(hour=23, minute=59, second=59, microsecond=999999)
    return base


@superadmin_requerido
@metodos("GET")
def auditoria_lista(request):
    """Muestra la bitácora inmutable de auditoría con filtros por admin, acción, entidad y fechas."""
    usuario_filtro = request.GET.get("usuario", "").strip()
    accion_filtro = request.GET.get("accion", "").strip().upper()
    entidad_filtro = request.GET.get("entidad", "").strip().upper()
    fecha_desde = request.GET.get("fecha_desde", "").strip()
    fecha_hasta = request.GET.get("fecha_hasta", "").strip()

    registros = RegistroAuditoria.objects.select_related("usuario").all()
    if usuario_filtro == "sin_usuario":
        registros = registros.filter(usuario__isnull=True)
    elif usuario_filtro.isdigit():
        registros = registros.filter(usuario_id=int(usuario_filtro))
    if accion_filtro:
        registros = registros.filter(accion=accion_filtro)
    if entidad_filtro:
        registros = registros.filter(entidad=entidad_filtro)

    dt_desde = _parsear_fecha_filtro(fecha_desde, fin_de_dia=False)
    dt_hasta = _parsear_fecha_filtro(fecha_hasta, fin_de_dia=True)
    if dt_desde is not None:
        registros = registros.filter(fecha__gte=dt_desde)
    if dt_hasta is not None:
        registros = registros.filter(fecha__lte=dt_hasta)

    contexto = {
        "registros": list(registros[:200]),
        "total": registros.count(),
        "administradores": list(Usuario.objects.all()),
        "usuario_filtro": usuario_filtro,
        "accion_filtro": accion_filtro,
        "entidad_filtro": entidad_filtro,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "acciones": [
            "CREAR", "EDITAR", "ELIMINAR", "CALIBRAR", "BLOQUEAR", "ACTIVAR",
            "LOGIN", "LOGIN_FALLIDO", "LOGOUT", "TEST", "REINTENTAR",
        ],
        "entidades": ["CLIENTE", "VEHICULO", "SENSOR", "USUARIO", "SISTEMA", "SESION", "ALERTA", "NOTIFICACION"],
    }
    return render(request, "admin/auditoria.html", contexto)


def _guardar_flash_notificaciones(request, exito: bool, texto: str, url_whatsapp: str = "") -> None:
    """Almacena un mensaje flash temporal en la sesión del administrador."""
    request.session["flash_notificaciones"] = {
        "tipo": "ok" if exito else "error",
        "texto": texto,
        "url_whatsapp": url_whatsapp,
    }


@admin_requerido
@metodos("GET")
def notificaciones_lista(request):
    """Muestra el historial de notificaciones multicanal con filtros por canal y estado."""
    canal_filtro = request.GET.get("canal", "").strip().upper()
    estado_filtro = request.GET.get("estado", "").strip().upper()
    notificaciones = NotificacionEnviada.objects.select_related("alerta")
    if canal_filtro:
        notificaciones = notificaciones.filter(canal=canal_filtro)
    if estado_filtro:
        notificaciones = notificaciones.filter(estado=estado_filtro)

    from django.conf import settings
    correo_admin = getattr(request, "admin_correo", "") or ""
    correo_smtp = getattr(settings, "EMAIL_HOST_USER", "").strip()
    correo_prueba = correo_smtp if (correo_smtp and correo_admin.endswith("@autosen.com")) else correo_admin

    contexto = {
        "notificaciones": list(notificaciones[:200]),
        "total": notificaciones.count(),
        "canal_filtro": canal_filtro,
        "estado_filtro": estado_filtro,
        "canales": ["EMAIL", "WHATSAPP", "TELEGRAM", "NAVEGADOR"],
        "estados": ["ENVIADO", "FALLIDO", "OMITIDO", "EN_COLA"],
        "flash": request.session.pop("flash_notificaciones", None),
        "correo_prueba": correo_prueba,
        "vehiculos_lista": list(Vehiculo.objects.select_related("cliente")),
        "telegram_chats": listar_chats_telegram(),
        "telegram_chat_defecto": getattr(settings, "TELEGRAM_CHAT_ID", "").strip(),
    }
    return render(request, "admin/notificaciones.html", contexto)


@admin_requerido
@metodos("POST")
def notificaciones_probar(request):
    """Envía un mensaje de prueba al canal elegido (Telegram, Email o WhatsApp) y registra auditoría."""
    canal = (parametro(request, "canal", requerido=False) or "").strip().upper()
    marca_tiempo = ahora().strftime("%Y-%m-%d %H:%M:%S")
    mensaje_prueba = f"✅ Prueba de conexión AutoSen ({marca_tiempo})"

    if canal == "TELEGRAM":
        from django.conf import settings

        chat_id_prueba = (request.POST.get("telegram_chat_id") or "").strip()
        exito, detalle = enviar_telegram(f"<b>{html.escape(mensaje_prueba)}</b>", chat_id=chat_id_prueba or None)
        chat_dest = chat_id_prueba or getattr(settings, "TELEGRAM_CHAT_ID", "") or "sin configurar"
        if not getattr(settings, "EN_PRUEBAS", False):
            NotificacionEnviada.objects.create(
                canal="TELEGRAM",
                destinatario=chat_dest,
                asunto="✅ Prueba de conexión AutoSen",
                mensaje=mensaje_prueba,
                estado="ENVIADO" if exito else "FALLIDO",
                detalle_error=None if exito else detalle,
            )
        registrar_auditoria(
            request, "TEST", "NOTIFICACION", "TELEGRAM",
            f"Prueba de canal Telegram a {chat_dest} ejecutada ({'éxito' if exito else 'fallo'}: {detalle})",
        )
        _guardar_flash_notificaciones(request, exito, f"Telegram: {detalle}")
    elif canal == "EMAIL":
        from django.conf import settings

        correo_admin = (request.admin.correo or "").strip()
        correo_smtp = getattr(settings, "EMAIL_HOST_USER", "").strip()
        correo_manual = (request.POST.get("correo_destino") or "").strip()
        destino_email = correo_manual or (
            correo_smtp if (correo_smtp and correo_admin.endswith("@autosen.com")) else correo_admin
        )
        if not destino_email:
            exito, detalle = False, "Tu cuenta de administrador no tiene un correo válido."
        else:
            html_prueba = (
                "<div style='font-family:Arial,sans-serif;padding:18px;border:1px solid #e5e7eb;border-radius:10px'>"
                f"<h2 style='margin:0 0 8px;color:#0d9488'>AutoSen</h2><p>{html.escape(mensaje_prueba)}</p></div>"
            )
            exito, detalle = enviar_email(
                destino_email, "✅ Prueba de conexión AutoSen", mensaje_prueba, html_prueba
            )
            if not getattr(settings, "EN_PRUEBAS", False):
                NotificacionEnviada.objects.create(
                    canal="EMAIL",
                    destinatario=destino_email,
                    asunto="✅ Prueba de conexión AutoSen",
                    mensaje=mensaje_prueba,
                    estado="ENVIADO" if exito else "FALLIDO",
                    detalle_error=None if exito else detalle,
                )
        registrar_auditoria(
            request, "TEST", "NOTIFICACION", "EMAIL",
            f"Prueba de canal Email a {destino_email or 'sin correo'} ({'éxito' if exito else 'fallo'}: {detalle})",
        )
        _guardar_flash_notificaciones(request, exito, f"Email ({destino_email or 'sin correo'}): {detalle}")
    elif canal == "WHATSAPP":
        from urllib.parse import quote

        telefono_raw = (parametro(request, "telefono", requerido=False) or "").strip()
        numero_norm = normalizar_telefono_whatsapp(telefono_raw)
        url_wa = ""
        if not numero_norm:
            exito, detalle = False, "Teléfono inválido. Ingresa un celular válido (ej. 3001234567 o +57 300 123 4567)."
        elif whatsapp_configurado():
            exito, detalle = enviar_whatsapp(numero_norm, mensaje_prueba)
        else:
            url_wa = f"https://api.whatsapp.com/send?phone={quote(numero_norm)}&text={quote(mensaje_prueba)}"
            NotificacionEnviada.objects.create(
                canal="WHATSAPP",
                destinatario=numero_norm,
                asunto="✅ Prueba de conexión AutoSen",
                mensaje=mensaje_prueba,
                estado="ENVIADO",
                detalle_error=None,
            )
            exito, detalle = True, f"Mensaje listo para +{numero_norm}. Haz clic en el botón para enviarlo por WhatsApp."
        registrar_auditoria(
            request, "TEST", "NOTIFICACION", "WHATSAPP",
            f"Prueba de canal WhatsApp a {numero_norm or telefono_raw or 'vacío'} ({'éxito' if exito else 'fallo'}: {detalle})",
        )
        _guardar_flash_notificaciones(request, exito, f"WhatsApp: {detalle}", url_whatsapp=url_wa)
    else:
        _guardar_flash_notificaciones(request, False, "Selecciona un canal válido para probar.")

    return redirect("/admin/notificaciones")


@admin_requerido
@metodos("POST")
def notificaciones_enviar(request):
    """Permite al administrador redactar y enviar un mensaje personalizado eligiendo canal(es), tipo y destinatario."""
    from urllib.parse import quote
    from django.conf import settings
    from core.notificaciones import renderizar_html_email_alerta

    canales_elegidos = [c.strip().upper() for c in request.POST.getlist("canales") if c.strip()]
    if not canales_elegidos:
        canal_unico = (request.POST.get("canal_unico") or "").strip().upper()
        if canal_unico == "TODOS":
            canales_elegidos = ["EMAIL", "TELEGRAM", "WHATSAPP", "NAVEGADOR"]
        elif canal_unico in ("EMAIL", "TELEGRAM", "WHATSAPP", "NAVEGADOR"):
            canales_elegidos = [canal_unico]

    if not canales_elegidos:
        _guardar_flash_notificaciones(request, False, "Selecciona al menos un canal de envío (Email, Telegram, WhatsApp o Navegador).")
        return redirect("/admin/notificaciones")

    tipo_msg = (request.POST.get("tipo_mensaje") or "FALLA_CRITICA").strip().upper()
    etiquetas_tipo = {
        "FALLA_CRITICA": ("FALLA CRÍTICA", "🔴", 85),
        "ADVERTENCIA": ("ADVERTENCIA PREVENTIVA", "🟡", 55),
        "MANTENIMIENTO": ("RECORDATORIO DE MANTENIMIENTO", "🔧", 25),
        "INFORMATIVO": ("COMUNICADO ADMINISTRATIVO", "ℹ️", 10),
    }
    tipo_str, icono_tipo, nivel_defecto = etiquetas_tipo.get(tipo_msg, ("NOTIFICACIÓN AUTOSEN", "📢", 50))

    vehiculo_id_raw = (request.POST.get("vehiculo_id") or "").strip()
    vehiculo = (
        Vehiculo.objects.select_related("cliente").filter(pk=int(vehiculo_id_raw)).first()
        if vehiculo_id_raw.isdigit()
        else None
    )
    cliente = vehiculo.cliente if vehiculo else None

    placa = (vehiculo.placa if (vehiculo and vehiculo.placa) else "GENERAL")
    nombre_veh = (vehiculo.nombre_vehiculo if vehiculo else "Vehículo / Flota AutoSen")
    propietario = (
        f"{cliente.nombre_cliente} {cliente.apellido_cliente}"
        if cliente
        else (request.POST.get("destinatario_nombre") or "Cliente AutoSen").strip() or "Cliente AutoSen"
    )

    correo_destino = (request.POST.get("correo_destino") or "").strip()
    if not correo_destino and cliente and cliente.correo:
        correo_destino = cliente.correo.strip()
    if not correo_destino:
        correo_destino = getattr(settings, "EMAIL_HOST_USER", "").strip()

    telefono_destino = (request.POST.get("telefono_destino") or "").strip()
    if not telefono_destino and cliente and cliente.telefono:
        telefono_destino = cliente.telefono.strip()

    sensor_nombre = (request.POST.get("sensor_nombre") or "Diagnóstico General OBD2").strip() or "Diagnóstico General OBD2"
    nivel_raw = (request.POST.get("nivel") or "").strip()
    try:
        nivel = max(0, min(100, int(nivel_raw))) if nivel_raw else nivel_defecto
    except ValueError:
        nivel = nivel_defecto

    asunto = (request.POST.get("asunto") or "").strip()
    if not asunto:
        asunto = f"{icono_tipo} [{tipo_str}] {sensor_nombre} - {placa}"

    mensaje_custom = (request.POST.get("mensaje") or "").strip()
    if not mensaje_custom:
        mensaje_custom = f"{tipo_str} en {nombre_veh} ({placa}): {sensor_nombre} registra un nivel de {nivel}%."

    fecha_actual = ahora()
    alerta_obj = Alerta.objects.create(
        vehiculo=vehiculo,
        placa_historica=vehiculo.placa if vehiculo else placa[:10],
        nombre_sensor=sensor_nombre[:120],
        tipo_sensor=tipo_msg[:50],
        valor=float(nivel),
        nivel=nivel,
        tipo="falla" if nivel >= 70 else "advertencia",
        mensaje=mensaje_custom,
        leida=0,
        fecha_alerta=fecha_actual,
    )

    resultados = []
    alguno_exitoso = False
    url_wa_boton = ""

    # 1. EMAIL
    if "EMAIL" in canales_elegidos:
        if not correo_destino:
            NotificacionEnviada.objects.create(
                canal="EMAIL", destinatario="sin correo", asunto=asunto,
                mensaje=mensaje_custom, estado="OMITIDO", detalle_error="Sin correo destinatario", alerta=alerta_obj,
            )
            resultados.append("EMAIL: Sin correo destinatario")
        else:
            cuerpo_txt = (
                f"{asunto}\n\n"
                f"Destinatario: {propietario}\n"
                f"Vehículo: {nombre_veh} (Placa: {placa})\n"
                f"Categoría / Sensor: {sensor_nombre} ({tipo_str})\n"
                f"Nivel: {nivel}%\n\n"
                f"Mensaje del Administrador:\n{mensaje_custom}\n\n"
                f"Fecha: {fecha_actual:%Y-%m-%d %H:%M:%S}"
            )
            html_em = renderizar_html_email_alerta(alerta_obj, nombre_veh, placa, propietario, asunto)
            exito_em, det_em = enviar_email(correo_destino, asunto, cuerpo_txt, html_em)
            NotificacionEnviada.objects.create(
                canal="EMAIL",
                destinatario=correo_destino,
                asunto=asunto[:150],
                mensaje=cuerpo_txt,
                estado="ENVIADO" if exito_em else "FALLIDO",
                detalle_error=None if exito_em else det_em,
                alerta=alerta_obj,
            )
            if exito_em:
                alguno_exitoso = True
                resultados.append(f"EMAIL ({correo_destino}): Enviado")
            else:
                resultados.append(f"EMAIL: {det_em}")

    # 2. TELEGRAM
    if "TELEGRAM" in canales_elegidos:
        telegram_chat_id = (request.POST.get("telegram_chat_id") or "").strip()
        lineas_tg = [
            f"🤖 <b>AutoSen — {html.escape(tipo_str)}</b>",
            f"{icono_tipo} <b>Asunto:</b> {html.escape(asunto)}",
            f"🚘 <b>Vehículo:</b> {html.escape(nombre_veh)} (<i>{html.escape(placa)}</i>)",
            f"👤 <b>Destinatario:</b> {html.escape(propietario)}",
            f"📡 <b>Sensor / Área:</b> {html.escape(sensor_nombre)} (<b>{nivel}%</b>)",
            f"📝 <b>Mensaje:</b> {html.escape(mensaje_custom)}",
            f"⏰ <b>Fecha:</b> {fecha_actual:%Y-%m-%d %H:%M:%S}",
        ]
        texto_tg = "\n".join(lineas_tg)[:4000]
        exito_tg, det_tg = enviar_telegram(texto_tg, chat_id=telegram_chat_id or None)
        chat_id_cfg = telegram_chat_id or getattr(settings, "TELEGRAM_CHAT_ID", "").strip() or "sin configurar"
        NotificacionEnviada.objects.create(
            canal="TELEGRAM",
            destinatario=chat_id_cfg,
            asunto=asunto[:150],
            mensaje=texto_tg,
            estado="ENVIADO" if exito_tg else "FALLIDO",
            detalle_error=None if exito_tg else det_tg,
            alerta=alerta_obj,
        )
        if exito_tg:
            alguno_exitoso = True
            resultados.append(f"TELEGRAM (chat {chat_id_cfg}): Enviado")
        else:
            resultados.append(f"TELEGRAM: {det_tg}")

    # 3. WHATSAPP
    if "WHATSAPP" in canales_elegidos:
        numero_norm = normalizar_telefono_whatsapp(telefono_destino)
        texto_wa = (
            f"{icono_tipo} *AutoSen — {tipo_str}*\n\n"
            f"Hola *{propietario}*,\n"
            f"Vehículo: *{nombre_veh}* (Placa: *{placa}*)\n"
            f"Motivo: {sensor_nombre} (Nivel: *{nivel}%*)\n\n"
            f"*{asunto}*\n{mensaje_custom}\n\n"
            f"Enviado desde el Panel Administrativo AutoSen."
        )
        if not numero_norm:
            NotificacionEnviada.objects.create(
                canal="WHATSAPP", destinatario=telefono_destino or "sin teléfono", asunto=asunto[:150],
                mensaje=texto_wa, estado="FALLIDO", detalle_error="Teléfono inválido o vacío", alerta=alerta_obj,
            )
            resultados.append("WHATSAPP: Ingresa un número celular válido")
        elif whatsapp_configurado():
            exito_wa, det_wa = enviar_whatsapp(numero_norm, texto_wa)
            NotificacionEnviada.objects.create(
                canal="WHATSAPP", destinatario=numero_norm, asunto=asunto[:150],
                mensaje=texto_wa, estado="ENVIADO" if exito_wa else "FALLIDO",
                detalle_error=None if exito_wa else det_wa, alerta=alerta_obj,
            )
            if exito_wa:
                alguno_exitoso = True
                resultados.append(f"WHATSAPP (+{numero_norm}): Enviado")
            else:
                resultados.append(f"WHATSAPP: {det_wa}")
        else:
            url_wa_boton = f"https://api.whatsapp.com/send?phone={quote(numero_norm)}&text={quote(texto_wa)}"
            NotificacionEnviada.objects.create(
                canal="WHATSAPP", destinatario=numero_norm, asunto=asunto[:150],
                mensaje=texto_wa, estado="ENVIADO", detalle_error=None, alerta=alerta_obj,
            )
            alguno_exitoso = True
            resultados.append(f"WHATSAPP (+{numero_norm}): Listo para abrir chat")

    # 4. NAVEGADOR
    if "NAVEGADOR" in canales_elegidos:
        NotificacionEnviada.objects.create(
            canal="NAVEGADOR",
            destinatario=correo_destino or "Navegadores Activos",
            asunto=f"AutoSen: {tipo_str}"[:150],
            mensaje=f"Placa {placa} - {sensor_nombre} ({nivel}%): {mensaje_custom}",
            estado="EN_COLA",
            detalle_error=None,
            alerta=alerta_obj,
        )
        alguno_exitoso = True
        resultados.append("NAVEGADOR: En cola para mostrar alerta en vivo")

    resumen = " | ".join(resultados)
    registrar_auditoria(
        request, "CREAR", "NOTIFICACION", alerta_obj.pk,
        f"Mensaje manual [{tipo_str}] enviado por {', '.join(canales_elegidos)} -> {resumen}",
    )
    _guardar_flash_notificaciones(request, alguno_exitoso, resumen, url_whatsapp=url_wa_boton)
    return redirect("/admin/notificaciones")


@admin_requerido
@metodos("POST")
def notificacion_reintentar(request, id: int):
    """Reintenta el envío de una notificación en estado FALLIDO (Telegram, Email o WhatsApp)."""
    notif = get_object_or_404(NotificacionEnviada, pk=id)
    if notif.estado != "FALLIDO" or notif.canal not in ("TELEGRAM", "EMAIL", "WHATSAPP"):
        _guardar_flash_notificaciones(
            request, False, "Solo se pueden reintentar notificaciones FALLIDAS de Telegram, Email o WhatsApp."
        )
        return redirect("/admin/notificaciones")

    exito, detalle = reintentar_notificacion(notif)
    registrar_auditoria(
        request,
        "REINTENTAR",
        "NOTIFICACION",
        notif.pk,
        f"Reintento de notificación #{notif.pk} ({notif.canal} -> {notif.destinatario}): {notif.estado} ({detalle})",
    )
    _guardar_flash_notificaciones(
        request,
        exito,
        f"Reintento {notif.canal} (#{notif.pk}): {'Enviado correctamente' if exito else detalle}",
    )
    return redirect("/admin/notificaciones")


@admin_requerido
@metodos("POST")
def simular_alerta(request):
    """Crea una alerta de prueba en caliente para verificar el despacho multicanal y Web Push."""
    from api.obd2 import crear_alerta_si_corresponde
    v = Vehiculo.objects.first()
    if not v:
        c = Cliente.objects.first()
        if not c:
            c = Cliente.objects.create(
                nombre_cliente="Prueba", apellido_cliente="AutoSen",
                correo="cliente@autosen.com", contrasena=cifrar_contrasena("cliente123"), estado="activo"
            )
        v = Vehiculo.objects.create(
            cliente=c, nombre_vehiculo="Vehículo de Prueba", marca="Chevrolet",
            modelo="2022-01-01", placa="TEST-999", color="Negro", tipo_placa="particular"
        )

    sensor = Sensor.objects.filter(vehiculo=v).first()
    sensor_nombre = sensor.nombre_sensor if sensor else "Sensor ECT (Temperatura)"
    sensor_tipo = sensor.tipo_sensor if sensor else "ECT"

    alerta = crear_alerta_si_corresponde(
        vehiculo=v,
        nombre_sensor=sensor_nombre,
        tipo_sensor=sensor_tipo,
        valor=98.0,
        nivel=85,
        sufijo_unidad=" °C"
    )
    registrar_auditoria(
        request, "TEST", "ALERTA", alerta.id_alerta if alerta else 0,
        f"Simulación de alerta crítica ejecutada para {v.nombre_vehiculo} ({v.placa}) - Notificaciones multicanal enviadas"
    )
    return redirect("/admin?alerta_simulada=1")


# ---------------------------------------------------------------------------
# Carga Masiva de Datos (SUPERADMIN y ADMIN)
# ---------------------------------------------------------------------------
@gestion_admin_requerido
@metodos("GET", "POST")
def carga_masiva(request):
    """Permite importar masivamente clientes, vehículos, sensores y lecturas desde Excel (.xlsx) o CSV."""
    tipo = (request.POST.get("tipo") or request.GET.get("tipo") or "integral").strip().lower()
    if tipo not in TIPOS_CARGA:
        tipo = "integral"

    contexto = {
        "tipo": tipo,
        "tipos_carga": TIPOS_CARGA,
        "resultado": None,
        "error": "",
    }
    if request.method != "POST":
        return render(request, "admin/carga_masiva.html", contexto)

    archivo = request.FILES.get("archivo")
    if archivo is None:
        contexto["error"] = "Selecciona un archivo Excel (.xlsx) o CSV (.csv) para continuar."
        return render(request, "admin/carga_masiva.html", contexto)

    filas, err_lectura = leer_archivo_tabular(archivo)
    if err_lectura:
        contexto["error"] = err_lectura
        return render(request, "admin/carga_masiva.html", contexto)

    accion = (request.POST.get("accion") or "previsualizar").strip().lower()
    omitir_errores = request.POST.get("modo_estricto") != "1"

    if accion == "importar":
        resultado = ejecutar_carga_masiva(tipo, filas, omitir_errores=omitir_errores)
        if resultado.get("importado"):
            registrar_auditoria(
                request,
                "CARGA_MASIVA",
                "SISTEMA",
                tipo.upper(),
                (
                    f"Carga masiva [{tipo}] ({archivo.name}): "
                    f"{resultado['creados_clientes']} cliente(s), "
                    f"{resultado['creados_vehiculos']} vehículo(s), "
                    f"{resultado['creados_sensores']} sensor(es), "
                    f"{resultado['creados_lecturas']} lectura(s) "
                    f"(errores omitidos: {resultado['errores']})"
                ),
            )
    else:
        resultado = analizar_carga_masiva(tipo, filas)
        resultado["importado"] = False

    contexto["resultado"] = resultado
    contexto["archivo_nombre"] = archivo.name
    return render(request, "admin/carga_masiva.html", contexto)


@gestion_admin_requerido
@metodos("GET")
def carga_masiva_plantilla(request):
    """Descarga una plantilla Excel (.xlsx) o CSV lista para llenar según el tipo de carga elegido."""
    tipo = (request.GET.get("tipo") or "integral").strip().lower()
    if tipo not in TIPOS_CARGA:
        tipo = "integral"
    formato = (request.GET.get("formato") or "xlsx").strip().lower()
    if formato not in ("xlsx", "csv"):
        formato = "xlsx"

    contenido, content_type, nombre_archivo = generar_plantilla_carga_masiva(tipo, formato)
    respuesta = HttpResponse(contenido, content_type=content_type)
    respuesta["Content-Disposition"] = f"attachment; filename={nombre_archivo}"
    return respuesta
