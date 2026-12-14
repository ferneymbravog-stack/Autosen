"""Pruebas automatizadas para el módulo de Carga Masiva (SuperAdmin y Admin)."""
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from openpyxl import Workbook

from core.models import Cliente, Lectura, RegistroAuditoria, Sensor, Vehiculo
from core.tests.fabricas import crear_usuario, login_admin


def _archivo_xlsx(nombre: str, filas: list[list]) -> SimpleUploadedFile:
    libro = Workbook()
    hoja = libro.active
    for fila in filas:
        hoja.append(fila)
    buf = BytesIO()
    libro.save(buf)
    return SimpleUploadedFile(
        nombre,
        buf.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


class CargaMasivaTests(TestCase):
    def setUp(self):
        self.superadmin = crear_usuario(correo="super@autosen.com", rol="SUPERADMIN")
        self.admin = crear_usuario(correo="admin@autosen.com", rol="ADMIN")
        self.soporte = crear_usuario(correo="soporte@autosen.com", rol="SOPORTE")

    def test_permisos_por_rol_y_descarga_plantillas(self):
        # Sin sesión redirige a login
        self.assertRedirects(self.client.get("/admin/carga-masiva"), "/admin/login", fetch_redirect_response=False)

        # SOPORTE no tiene acceso (403)
        cli_sop = Client()
        login_admin(cli_sop, self.soporte)
        self.assertEqual(cli_sop.get("/admin/carga-masiva").status_code, 403)
        self.assertEqual(cli_sop.get("/admin/carga-masiva/plantilla").status_code, 403)

        # SUPERADMIN y ADMIN sí acceden y pueden descargar plantillas Excel y CSV
        for usuario in (self.superadmin, self.admin):
            cli = Client()
            login_admin(cli, usuario)
            self.assertEqual(cli.get("/admin/carga-masiva").status_code, 200)
            r_xlsx = cli.get("/admin/carga-masiva/plantilla?tipo=integral&formato=xlsx")
            self.assertEqual(r_xlsx.status_code, 200)
            self.assertIn("spreadsheetml", r_xlsx["Content-Type"])
            r_csv = cli.get("/admin/carga-masiva/plantilla?tipo=lecturas&formato=csv")
            self.assertEqual(r_csv.status_code, 200)
            self.assertIn("text/csv", r_csv["Content-Type"])

    def test_vista_previa_no_guarda_datos_y_reporta_errores(self):
        cli = Client(enforce_csrf_checks=True)
        login_admin(cli, self.admin)
        cli.get("/admin/carga-masiva")
        csrf = cli.cookies["csrftoken"].value

        csv_contenido = (
            "nombre,apellido,correo,telefono,contrasena,nombre_vehiculo,marca,modelo,color,placa,tipo_placa,elm_mac\n"
            "Pedro,Pérez,pedro@test.com,3001112233,Clave123,Corolla,Toyota,2022,Blanco,COR111,particular,\n"
            "Ana,Mala,correo-invalido,3001112233,12,Spark,Chevrolet,2020,Gris,SPK222,particular,\n"
        ).encode("utf-8")
        archivo = SimpleUploadedFile("flota.csv", csv_contenido, content_type="text/csv")

        r = cli.post(
            "/admin/carga-masiva",
            {"csrfmiddlewaretoken": csrf, "tipo": "integral", "accion": "previsualizar", "archivo": archivo},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["resultado"]["validas"], 1)
        self.assertEqual(r.context["resultado"]["errores"], 1)
        # En previsualización no se crea nada en la BD
        self.assertEqual(Cliente.objects.count(), 0)
        self.assertEqual(Vehiculo.objects.count(), 0)

    def test_importar_flota_integral_xlsx_reutiliza_cliente_crea_sensores_y_audita(self):
        cli = Client(enforce_csrf_checks=True)
        login_admin(cli, self.superadmin)
        cli.get("/admin/carga-masiva")
        csrf = cli.cookies["csrftoken"].value

        archivo = _archivo_xlsx(
            "flota.xlsx",
            [
                ["nombre", "apellido", "correo", "telefono", "contrasena",
                 "nombre_vehiculo", "marca", "modelo", "color", "placa", "tipo_placa", "elm_mac"],
                ["Carlos", "Vega", "carlos@test.com", "3001234567", "Clave123",
                 "Mazda 3", "Mazda", 2022, "Rojo", "mzd-123", "particular", ""],
                ["Carlos", "Vega", "carlos@test.com", "3001234567", "Clave123",
                 "Tracker", "Chevrolet", 2023, "Negro", "TRK456", "particular", "AA:BB:CC:11:22:33"],
                # Placa duplicada en la misma hoja -> se omite con error sin tumbar las válidas
                ["Otro", "Usuario", "otro@test.com", "", "Clave123",
                 "Onix", "Chevrolet", 2021, "Azul", "MZD123", "particular", ""],
            ],
        )

        r = cli.post(
            "/admin/carga-masiva",
            {"csrfmiddlewaretoken": csrf, "tipo": "integral", "accion": "importar", "archivo": archivo},
        )
        self.assertEqual(r.status_code, 200)
        res = r.context["resultado"]
        self.assertTrue(res["importado"])
        self.assertEqual(res["creados_clientes"], 1)
        self.assertEqual(res["creados_vehiculos"], 2)
        self.assertEqual(res["creados_sensores"], 8)
        self.assertEqual(res["errores"], 1)
        self.assertEqual(Cliente.objects.filter(correo="carlos@test.com").count(), 1)
        self.assertEqual(Vehiculo.objects.count(), 2)
        self.assertEqual(Sensor.objects.count(), 8)
        self.assertTrue(
            RegistroAuditoria.objects.filter(usuario=self.superadmin, accion="CARGA_MASIVA").exists()
        )

    def test_importar_lecturas_actualiza_sensor_y_modo_estricto_revierte(self):
        cli = Client(enforce_csrf_checks=True)
        login_admin(cli, self.admin)
        cli.get("/admin/carga-masiva")
        csrf = cli.cookies["csrftoken"].value

        # Primero creamos cliente + vehículo
        c = Cliente.objects.create(
            nombre_cliente="Lucía", apellido_cliente="Paz", correo="lucia@test.com", contrasena="x", estado="activo"
        )
        v = Vehiculo.objects.create(
            cliente=c, nombre_vehiculo="Rio", marca="Kia", modelo="2021-01-01",
            color="Gris", placa="KIA999", tipo_placa="particular",
        )
        sensor = Sensor.objects.create(
            vehiculo=v, nombre_sensor="Temperatura refrigerante", tipo_sensor="TEMP", nivel=0, estado="OK"
        )

        # Modo estricto con 1 error no importa ninguna fila
        csv_estricto = (
            "placa,nombre_sensor,tipo_sensor,valor,unidad\n"
            "KIA999,Temperatura refrigerante,TEMP,95,°C\n"
            "NOEXISTE,Temperatura refrigerante,TEMP,90,°C\n"
        ).encode("utf-8")
        r_est = cli.post(
            "/admin/carga-masiva",
            {
                "csrfmiddlewaretoken": csrf,
                "tipo": "lecturas",
                "accion": "importar",
                "modo_estricto": "1",
                "archivo": SimpleUploadedFile("lec_err.csv", csv_estricto, content_type="text/csv"),
            },
        )
        self.assertFalse(r_est.context["resultado"]["importado"])
        self.assertEqual(Lectura.objects.count(), 0)

        # Importación válida de lectura actualiza Lectura y Sensor.nivel
        csv_ok = (
            "placa;nombre_sensor;tipo_sensor;valor;unidad\n"
            "KIA999;Temperatura refrigerante;TEMP;95;°C\n"
        ).encode("utf-8")
        r_ok = cli.post(
            "/admin/carga-masiva",
            {
                "csrfmiddlewaretoken": csrf,
                "tipo": "lecturas",
                "accion": "importar",
                "archivo": SimpleUploadedFile("lec_ok.csv", csv_ok, content_type="text/csv"),
            },
        )
        self.assertTrue(r_ok.context["resultado"]["importado"])
        self.assertEqual(r_ok.context["resultado"]["creados_lecturas"], 1)
        sensor.refresh_from_db()
        self.assertEqual((sensor.nivel, sensor.estado), (75, "FALLA"))
