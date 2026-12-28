using System.Net;
using System.Security.Claims;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Driver_Manager_Web.Controllers;
using Driver_Manager_Web.Models;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Authentication.Cookies;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using MySqlConnector;
using Xunit;

namespace Driver_Manager_Web.Tests;

[CollectionDefinition("Pbl4WebSystem", DisableParallelization = true)]
public sealed class WebSystemCollection;

[Collection("Pbl4WebSystem")]
public sealed class SystemControllerTests
{
    private const string ServiceKey = "PBL4_TEST_SERVICE_KEY_DOTNET";
    private const string StreamKey = "PBL4_TEST_STREAM_KEY_DOTNET";
    private const string ConnStr = "Server=127.0.0.1;Port=3306;Database=driverwebdb;User ID=root;Password=;CharSet=utf8mb4;";

    private static IConfiguration BuildConfig(string streamBaseUrl = "http://127.0.0.1:18999/")
    {
        var cfg = new ConfigurationBuilder()
            .AddInMemoryCollection(new Dictionary<string, string?>
            {
                ["ConnectionStrings:DefaultConnection"] = ConnStr,
                ["AiStream:ServiceKey"] = ServiceKey,
                ["AiStream:StreamKey"] = StreamKey,
                ["AiStream:BaseUrl"] = streamBaseUrl,
            })
            .Build();
        Database.Configure(cfg);
        return cfg;
    }

    private static ControllerContext MakeUserContext(string role, string id, string username,
        Dictionary<string, string>? headers = null)
    {
        var ctx = new DefaultHttpContext();
        var claims = new[]
        {
            new Claim(ClaimTypes.NameIdentifier, id),
            new Claim(ClaimTypes.Name, username),
            new Claim(ClaimTypes.Role, role),
        };
        ctx.User = new ClaimsPrincipal(new ClaimsIdentity(claims, "TestCookie"));
        if (headers is not null)
        {
            foreach (var kv in headers)
                ctx.Request.Headers[kv.Key] = kv.Value;
        }
        return new ControllerContext { HttpContext = ctx };
    }

    private static IFormFile MakeJpegFormFile(byte[] bytes, string fileName = "evidence.jpg")
    {
        var ms = new MemoryStream(bytes);
        return new FormFile(ms, 0, bytes.Length, "image", fileName)
        {
            Headers = new HeaderDictionary(),
            ContentType = "image/jpeg"
        };
    }

    private static byte[] ValidJpegBytes() => [0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46, 0x49, 0x46, 0xFF, 0xD9];

    private static string SignEvidenceHex(string driverId, string plate, string sessionIdHex)
    {
        var payload = Encoding.UTF8.GetBytes($"pbl4-evidence\n{sessionIdHex}\n{driverId}\n{plate}");
        return Convert.ToHexString(HMACSHA256.HashData(Encoding.UTF8.GetBytes(ServiceKey), payload));
    }

    private static async Task CleanupTestEntityAsync(string driverId, string plate)
    {
        await using var conn = new MySqlConnection(ConnStr);
        await conn.OpenAsync();
        const string sql = """
            DELETE sp FROM salarypayments sp
            INNER JOIN salarystructures ss ON ss.id = sp.salary_id
            WHERE ss.driver_id = @driver;
            DELETE FROM salarystructures WHERE driver_id = @driver;
            DELETE FROM demeritpoints WHERE driver_id = @driver;
            DELETE FROM ai_driving_events WHERE driver_id = @driver OR vehicle_plate = @plate;
            DELETE FROM vehicles WHERE license_plate = @plate OR driver_id = @driver;
            DELETE FROM drivers WHERE id = @driver;
            DELETE FROM accounts WHERE id = @driver;
            """;
        await using var cmd = new MySqlCommand(sql, conn);
        cmd.Parameters.AddWithValue("@driver", driverId);
        cmd.Parameters.AddWithValue("@plate", plate);
        await cmd.ExecuteNonQueryAsync();
    }

    private static async Task SeedTestDriverAsync(string driverId, string fullName, string plate, DateTime localNow)
    {
        await CleanupTestEntityAsync(driverId, plate);
        await using var conn = new MySqlConnection(ConnStr);
        await conn.OpenAsync();
        var hash = BCrypt.Net.BCrypt.HashPassword("TestPass123!");
        const string sql = """
            INSERT INTO accounts (id, username, password_hash) VALUES (@id, @user, @hash);
            INSERT INTO drivers (id, full_name, phone, license_type, is_suspended) VALUES (@id, @name, '0900000000', 'B2', 0);
            INSERT INTO vehicles (license_plate, vehicle_name, route, device_info, driver_id) VALUES (@plate, 'Xe Test E2E', 'Tuyen Test', 'ESP32-TEST', @id);
            INSERT INTO salarystructures (driver_id, period_month, period_year, base_salary, route_allowance, bonus, penalty)
            VALUES (@id, @month, @year, 10000000.00, 500000.00, 0.00, 0.00);
            INSERT INTO salarypayments (salary_id, payment_status) VALUES (LAST_INSERT_ID(), 'Chưa thanh toán');
            """;
        await using var cmd = new MySqlCommand(sql, conn);
        cmd.Parameters.AddWithValue("@id", driverId);
        cmd.Parameters.AddWithValue("@user", $"user_{driverId.ToLowerInvariant()}");
        cmd.Parameters.AddWithValue("@hash", hash);
        cmd.Parameters.AddWithValue("@name", fullName);
        cmd.Parameters.AddWithValue("@plate", plate);
        cmd.Parameters.AddWithValue("@month", localNow.Month);
        cmd.Parameters.AddWithValue("@year", localNow.Year);
        await cmd.ExecuteNonQueryAsync();
    }

    private static int GetFreeTcpPort()
    {
        using var listener = new System.Net.Sockets.TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        return ((IPEndPoint)listener.LocalEndpoint).Port;
    }

    private static T AssertJsonRoundTrip<T>(object? value)
    {
        var json = JsonSerializer.Serialize(value);
        return JsonSerializer.Deserialize<T>(json, new JsonSerializerOptions { PropertyNameCaseInsensitive = true })!;
    }

    [Fact]
    public async Task AiInternal_And_EventValidation_RejectsUnauthorizedAndMalformedRequests()
    {
        var cfg = BuildConfig();
        var aiController = new AiDriverValidationController(cfg)
        {
            ControllerContext = MakeUserContext("Admin", "AD-01", "admin")
        };

        // Missing service key -> 401
        var unauth = await aiController.ValidateDriver(new("TX-001"), CancellationToken.None);
        Assert.IsType<UnauthorizedObjectResult>(unauth);

        // Provide valid service key
        aiController.ControllerContext.HttpContext.Request.Headers["X-PBL4-Service-Key"] = ServiceKey;
        Assert.IsType<BadRequestObjectResult>(await aiController.ValidateDriver(new("ADMIN-1"), CancellationToken.None));
        Assert.IsType<NotFoundObjectResult>(await aiController.ValidateDriver(new("TX-99999999"), CancellationToken.None));

        // SaveEvent checks: wrong key, non-JPEG bytes, bad eventType, tampered HMAC
        aiController.ControllerContext.HttpContext.Request.Headers["X-PBL4-Service-Key"] = "WRONG";
        var badKeySave = await aiController.SaveEvent(Guid.NewGuid(), Guid.NewGuid(), "TX-999001", "99Z-99901",
            DateTimeOffset.UtcNow, null, "drowsy", MakeJpegFormFile(ValidJpegBytes()), CancellationToken.None);
        Assert.IsType<UnauthorizedResult>(badKeySave);

        aiController.ControllerContext.HttpContext.Request.Headers["X-PBL4-Service-Key"] = ServiceKey;
        var badTypeSave = await aiController.SaveEvent(Guid.NewGuid(), Guid.NewGuid(), "TX-999001", "99Z-99901",
            DateTimeOffset.UtcNow, null, "yawn", MakeJpegFormFile(ValidJpegBytes()), CancellationToken.None);
        Assert.IsType<BadRequestResult>(badTypeSave);

        var badJpegSave = await aiController.SaveEvent(Guid.NewGuid(), Guid.NewGuid(), "TX-999001", "99Z-99901",
            DateTimeOffset.UtcNow, null, "drowsy", MakeJpegFormFile([1, 2, 3, 4, 5]), CancellationToken.None);
        Assert.IsType<BadRequestResult>(badJpegSave);

        var badHmacSave = await aiController.SaveEvent(Guid.NewGuid(), Guid.NewGuid(), "TX-999001", "99Z-99901",
            DateTimeOffset.UtcNow, new string('0', 64), "distracted", MakeJpegFormFile(ValidJpegBytes()), CancellationToken.None);
        Assert.IsType<BadRequestResult>(badHmacSave);

        // Events, Payroll, Finance validation guards
        var eventsController = new AiDrivingEventsController
        {
            ControllerContext = MakeUserContext("Admin", "AD-01", "admin")
        };
        Assert.IsType<BadRequestResult>(await eventsController.List(null, null, "invalid_type", null, null, null, CancellationToken.None));
        Assert.IsType<BadRequestObjectResult>(await eventsController.Review(1, new("approved", 0), CancellationToken.None));
        Assert.IsType<BadRequestObjectResult>(await eventsController.Review(1, new("approved", 11), CancellationToken.None));
        Assert.IsType<BadRequestResult>(await eventsController.Review(1, new("other", 3), CancellationToken.None));

        var payroll = new PayrollController { ControllerContext = MakeUserContext("Admin", "AD-01", "admin") };
        Assert.IsType<BadRequestObjectResult>(await payroll.Get(month: 0, year: 2026));

        var finance = new FinanceController { ControllerContext = MakeUserContext("Admin", "AD-01", "admin") };
        Assert.IsType<BadRequestObjectResult>(await finance.Report(type: "quarter", year: 2026, period: 1));

        Assert.Equal(100_000, PayrollDeductions.VndPerPoint);
        Assert.True(ViolationPeriod.IsCurrentMonth(DateTime.UtcNow.AddHours(7)));
        Assert.False(ViolationPeriod.IsCurrentMonth(new DateTime(2020, 1, 1)));
    }

    [Fact]
    public async Task AiStreamController_ProxiesStreamHubStatus_Calibrate_And_OfflineErrors()
    {
        const string driverId = "TX-999002";
        const string plate = "99Z-99902";
        var sessionId = Guid.NewGuid().ToString("N");
        var localNow = DateTime.UtcNow.AddHours(7);

        var port = GetFreeTcpPort();
        var baseUrl = $"http://127.0.0.1:{port}/";
        var cfg = BuildConfig(baseUrl);

        var services = new ServiceCollection();
        services.AddHttpClient("AiStream", c => c.BaseAddress = new Uri(baseUrl));
        await using var sp = services.BuildServiceProvider();
        var factory = sp.GetRequiredService<IHttpClientFactory>();

        using var listener = new HttpListener();
        listener.Prefixes.Add(baseUrl);
        listener.Start();

        var streamReady = true;
        var calibratedCalled = false;
        string? observedKey = null;

        using var cts = new CancellationTokenSource();
        var serverTask = Task.Run(async () =>
        {
            while (!cts.IsCancellationRequested)
            {
                HttpListenerContext ctx;
                try { ctx = await listener.GetContextAsync(); }
                catch { break; }

                observedKey = ctx.Request.Headers["X-AI-Stream-Key"];
                var path = ctx.Request.Url?.AbsolutePath ?? "";
                byte[] body;
                if (path == "/status")
                {
                    ctx.Response.StatusCode = 200;
                    ctx.Response.ContentType = "application/json";
                    body = Encoding.UTF8.GetBytes(JsonSerializer.Serialize(new
                    {
                        driver_id = driverId,
                        driver_name = "Test Proxy Driver",
                        session_id = sessionId,
                        ready = streamReady,
                    }));
                }
                else if (path == "/calibrate")
                {
                    calibratedCalled = ctx.Request.QueryString["session_id"] == sessionId && observedKey == StreamKey;
                    ctx.Response.StatusCode = calibratedCalled ? 200 : 400;
                    body = Encoding.UTF8.GetBytes("{\"ok\":true}");
                }
                else
                {
                    ctx.Response.StatusCode = 404;
                    body = [];
                }
                ctx.Response.ContentLength64 = body.Length;
                await ctx.Response.OutputStream.WriteAsync(body);
                ctx.Response.Close();
            }
        });

        try
        {
            await SeedTestDriverAsync(driverId, "Test Proxy Driver", plate, localNow);
            var controller = new AiStreamController(factory, cfg)
            {
                ControllerContext = MakeUserContext("Admin", "AD-01", "admin")
            };

            // 1. Live StreamHub ready
            var okStatus = Assert.IsType<OkObjectResult>(await controller.VehicleStatus(plate, CancellationToken.None));
            var statusJson = AssertJsonRoundTrip<JsonElement>(okStatus.Value);
            Assert.True(statusJson.GetProperty("ready").GetBoolean());
            Assert.Equal(driverId, statusJson.GetProperty("driverId").GetString());
            Assert.Equal(sessionId, statusJson.GetProperty("sessionId").GetString());

            // 2. Camera dropped (ready=false) -> session preserved
            streamReady = false;
            var recoverStatus = Assert.IsType<OkObjectResult>(await controller.VehicleStatus(plate, CancellationToken.None));
            var recJson = AssertJsonRoundTrip<JsonElement>(recoverStatus.Value);
            Assert.False(recJson.GetProperty("ready").GetBoolean());
            Assert.True(recJson.GetProperty("active").GetBoolean());
            Assert.Equal(sessionId, recJson.GetProperty("sessionId").GetString());

            // 3. Remote calibration passes X-AI-Stream-Key + session_id
            var calResult = Assert.IsType<OkObjectResult>(await controller.Calibrate(plate, CancellationToken.None));
            Assert.True(AssertJsonRoundTrip<JsonElement>(calResult.Value).GetProperty("requested").GetBoolean());
            Assert.True(calibratedCalled);

            // 4. StreamHub offline -> 503 Service Unavailable
            cts.Cancel();
            listener.Stop();
            var offlineResult = Assert.IsType<ObjectResult>(await controller.VehicleStatus(plate, CancellationToken.None));
            Assert.Equal(503, offlineResult.StatusCode);
        }
        finally
        {
            cts.Cancel();
            try { listener.Stop(); } catch { }
            await serverTask;
            await CleanupTestEntityAsync(driverId, plate);
        }
    }

    [Fact]
    public async Task FullWebMySqlLifecycle_QrValidate_Upload_Review_Payroll_And_PeriodLock()
    {
        const string driverId = "TX-999001";
        const string plate = "99Z-99901";
        var localNow = DateTime.UtcNow.AddHours(7);
        var cfg = BuildConfig();

        try
        {
            await SeedTestDriverAsync(driverId, "Nguyen Van Test", plate, localNow);

            // 1. Validate QR driver assignment
            var aiController = new AiDriverValidationController(cfg)
            {
                ControllerContext = MakeUserContext("Admin", "AD-01", "admin", new() { ["X-PBL4-Service-Key"] = ServiceKey })
            };
            var validateOk = Assert.IsType<OkObjectResult>(await aiController.ValidateDriver(new(driverId), CancellationToken.None));
            var valJson = AssertJsonRoundTrip<JsonElement>(validateOk.Value);
            Assert.Equal(plate, valJson.GetProperty("vehiclePlate").GetString());
            var sessionIdStr = valJson.GetProperty("sessionId").GetString()!;
            var sessionId = Guid.ParseExact(sessionIdStr, "N");
            var evidenceSession = valJson.GetProperty("evidenceSession").GetString()!;
            Assert.Equal(SignEvidenceHex(driverId, plate, sessionIdStr), evidenceSession, StringComparer.OrdinalIgnoreCase);

            // 2. Upload phone_use, drowsy, distracted, plus unclassified (204)
            var phoneEventId = Guid.NewGuid();
            var drowsyEventId = Guid.NewGuid();
            var distractedEventId = Guid.NewGuid();
            var lockedDistractedId = Guid.NewGuid();
            foreach (var (eid, etype) in new[]
                     {
                         (phoneEventId, "phone_use"),
                         (drowsyEventId, "drowsy"),
                         (distractedEventId, "distracted"),
                         (lockedDistractedId, "distracted"),
                     })
            {
                var saveRes = await aiController.SaveEvent(
                    eid, sessionId, driverId, plate, DateTimeOffset.UtcNow, evidenceSession, etype,
                    MakeJpegFormFile(ValidJpegBytes()), CancellationToken.None);
                Assert.IsType<OkResult>(saveRes);
            }
            var ignoredSave = await aiController.SaveEvent(
                Guid.NewGuid(), sessionId, driverId, plate, DateTimeOffset.UtcNow, evidenceSession, null,
                MakeJpegFormFile(ValidJpegBytes()), CancellationToken.None);
            Assert.IsType<NoContentResult>(ignoredSave);

            // Look up inserted DB primary keys
            var dbIds = new Dictionary<string, long>();
            await using (var conn = new MySqlConnection(ConnStr))
            {
                await conn.OpenAsync();
                await using var cmd = new MySqlCommand(
                    "SELECT event_id, id, points_deducted, review_status FROM ai_driving_events WHERE driver_id = @d", conn);
                cmd.Parameters.AddWithValue("@d", driverId);
                await using var reader = await cmd.ExecuteReaderAsync();
                while (await reader.ReadAsync())
                    dbIds[reader.GetString(0)] = reader.GetInt64(1);
            }
            Assert.Equal(4, dbIds.Count);

            // 3. Admin approves phone_use (3), drowsy (1), distracted (custom 4 points)
            var adminEvents = new AiDrivingEventsController
            {
                ControllerContext = MakeUserContext("Admin", "AD-01", "admin")
            };
            var rPhone = Assert.IsType<OkObjectResult>(await adminEvents.Review(
                dbIds[phoneEventId.ToString("N")], new("approved", 3), CancellationToken.None));
            Assert.Equal(3, AssertJsonRoundTrip<JsonElement>(rPhone.Value).GetProperty("pointsDeducted").GetInt32());

            var rDrowsy = Assert.IsType<OkObjectResult>(await adminEvents.Review(
                dbIds[drowsyEventId.ToString("N")], new("approved", 1), CancellationToken.None));
            Assert.Equal(1, AssertJsonRoundTrip<JsonElement>(rDrowsy.Value).GetProperty("pointsDeducted").GetInt32());

            var rDistracted = Assert.IsType<OkObjectResult>(await adminEvents.Review(
                dbIds[distractedEventId.ToString("N")], new("approved", 4), CancellationToken.None));
            Assert.Equal(4, AssertJsonRoundTrip<JsonElement>(rDistracted.Value).GetProperty("pointsDeducted").GetInt32());

            // 4. Driver views demerits, payroll & evidence image; another driver cannot access
            var driverEvents = new AiDrivingEventsController
            {
                ControllerContext = MakeUserContext("Driver", driverId, "driver_test")
            };
            var listRes = Assert.IsType<OkObjectResult>(await driverEvents.List(
                null, null, "violations", null, localNow.Month, localNow.Year, CancellationToken.None));
            var listed = AssertJsonRoundTrip<JsonElement>(listRes.Value).GetProperty("events");
            Assert.Equal(4, listed.GetArrayLength());

            var imgRes = Assert.IsType<FileContentResult>(await driverEvents.Image(
                dbIds[distractedEventId.ToString("N")], CancellationToken.None));
            Assert.Equal("image/jpeg", imgRes.ContentType);
            Assert.Equal(ValidJpegBytes(), imgRes.FileContents);

            var otherDriverEvents = new AiDrivingEventsController
            {
                ControllerContext = MakeUserContext("Driver", "TX-999999", "other_driver")
            };
            Assert.IsType<NotFoundResult>(await otherDriverEvents.Image(
                dbIds[distractedEventId.ToString("N")], CancellationToken.None));

            var driverPortal = new DriverPortalController
            {
                ControllerContext = MakeUserContext("Driver", driverId, "driver_test")
            };
            var demeritRes = Assert.IsType<OkObjectResult>(await driverPortal.Demerits(localNow.Month, localNow.Year, CancellationToken.None));
            Assert.NotNull(demeritRes.Value);

            // 5. Payroll verifies 3 + 1 + 4 = 8 points = 800,000 VND penalty -> Net = 9,700,000 (10M + 500k allowance - 800k)
            var payroll = new PayrollController { ControllerContext = MakeUserContext("Admin", "AD-01", "admin") };
            var payOk = Assert.IsType<OkObjectResult>(await payroll.Get(localNow.Month, localNow.Year, driverId));
            var payList = AssertJsonRoundTrip<JsonElement>(payOk.Value);
            Assert.Equal(1, payList.GetArrayLength());
            Assert.Equal(800_000m, payList[0].GetProperty("deduction").GetDecimal());
            Assert.Equal(9_700_000m, payList[0].GetProperty("netSalary").GetDecimal());

            // Admin Overview & Finance checks succeed
            var overview = new OverviewController { ControllerContext = MakeUserContext("Admin", "AD-01", "admin") };
            Assert.IsType<OkObjectResult>(await overview.GetStats());
            Assert.IsType<OkObjectResult>(await overview.GetViolationStats(localNow.Month, localNow.Year, CancellationToken.None));
            var finance = new FinanceController { ControllerContext = MakeUserContext("Admin", "AD-01", "admin") };
            Assert.IsType<OkObjectResult>(await finance.Report("month", localNow.Year, localNow.Month));

            // 6. Delete drowsy (unpaid current month) -> 204; deduction drops to 700,000
            Assert.IsType<NoContentResult>(await adminEvents.Delete(dbIds[drowsyEventId.ToString("N")], CancellationToken.None));
            var payAfterDel = Assert.IsType<OkObjectResult>(await payroll.Get(localNow.Month, localNow.Year, driverId));
            Assert.Equal(700_000m, AssertJsonRoundTrip<JsonElement>(payAfterDel.Value)[0].GetProperty("deduction").GetDecimal());

            // 7. Lock payroll -> both Delete and Review(approved) must return 409 Conflict
            await using (var conn = new MySqlConnection(ConnStr))
            {
                await conn.OpenAsync();
                await using var cmd = new MySqlCommand("""
                    UPDATE salarypayments sp
                    INNER JOIN salarystructures ss ON ss.id = sp.salary_id
                    SET sp.payment_status = 'Đã thanh toán'
                    WHERE ss.driver_id = @d AND ss.period_month = @m AND ss.period_year = @y
                    """, conn);
                cmd.Parameters.AddWithValue("@d", driverId);
                cmd.Parameters.AddWithValue("@m", localNow.Month);
                cmd.Parameters.AddWithValue("@y", localNow.Year);
                await cmd.ExecuteNonQueryAsync();
            }

            Assert.IsType<ConflictObjectResult>(await adminEvents.Delete(dbIds[phoneEventId.ToString("N")], CancellationToken.None));
            Assert.IsType<ConflictObjectResult>(await adminEvents.Review(
                dbIds[lockedDistractedId.ToString("N")], new("approved", 2), CancellationToken.None));
        }
        finally
        {
            await CleanupTestEntityAsync(driverId, plate);
        }
    }

    [Fact]
    public async Task Auth_Account_Driver_And_Vehicle_Controllers_WorkAndEnforceGuards()
    {
        const string driverId = "TX-999004";
        const string plate = "99Z-99904";
        var localNow = DateTime.UtcNow.AddHours(7);
        BuildConfig();

        var services = new ServiceCollection();
        services.AddLogging();
        services.AddAuthentication(CookieAuthenticationDefaults.AuthenticationScheme).AddCookie();
        await using var sp = services.BuildServiceProvider();

        try
        {
            await SeedTestDriverAsync(driverId, "Auth Guard Test", plate, localNow);

            var authHttp = new DefaultHttpContext { RequestServices = sp };
            var authController = new AuthController
            {
                ControllerContext = new ControllerContext { HttpContext = authHttp }
            };

            Assert.IsType<BadRequestObjectResult>(await authController.Login(new("", "")));
            Assert.IsType<UnauthorizedObjectResult>(await authController.Login(new($"user_{driverId.ToLowerInvariant()}", "WrongPass")));
            var okLogin = Assert.IsType<OkObjectResult>(await authController.Login(new($"user_{driverId.ToLowerInvariant()}", "TestPass123!")));
            var loginJson = AssertJsonRoundTrip<JsonElement>(okLogin.Value);
            Assert.Equal("Driver", loginJson.GetProperty("role").GetString());

            var accounts = new AccountController { ControllerContext = MakeUserContext("Admin", "AD-01", "admin") };
            var chk = Assert.IsType<OkObjectResult>(await accounts.CheckUsername($"user_{driverId.ToLowerInvariant()}"));
            Assert.True(AssertJsonRoundTrip<JsonElement>(chk.Value).GetProperty("exists").GetBoolean());

            var drivers = new DriversController { ControllerContext = MakeUserContext("Admin", "AD-01", "admin") };
            Assert.IsType<OkObjectResult>(await drivers.GetAll(driverId));

            var vehicles = new VehiclesController { ControllerContext = MakeUserContext("Admin", "AD-01", "admin") };
            Assert.IsType<OkObjectResult>(await vehicles.GetByPlate(plate));
            Assert.IsType<NotFoundObjectResult>(await vehicles.GetByPlate("99Z-00000"));
        }
        finally
        {
            await CleanupTestEntityAsync(driverId, plate);
        }
    }
}
