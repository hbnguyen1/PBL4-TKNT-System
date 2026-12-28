using Microsoft.AspNetCore.Authentication.Cookies;
using Microsoft.AspNetCore.Authorization;
using Microsoft.Extensions.FileProviders;
using Driver_Manager_Web.Models;
using MySqlConnector;

var builder = WebApplication.CreateBuilder(args);
Database.Configure(builder.Configuration);

builder.Services.AddControllers();
builder.Services.AddOpenApi();
builder.Services.AddHttpClient("AiStream", client =>
{
    client.BaseAddress = new Uri(builder.Configuration["AiStream:BaseUrl"] ?? "http://127.0.0.1:8001/");
    client.Timeout = TimeSpan.FromSeconds(15);
});

builder.Services
    .AddAuthentication(CookieAuthenticationDefaults.AuthenticationScheme)
    .AddCookie(options =>
    {
        options.Cookie.Name = "DriverWebAuth";
        options.Cookie.HttpOnly = true;
        options.Cookie.SameSite = SameSiteMode.Lax;
        options.Cookie.SecurePolicy = CookieSecurePolicy.SameAsRequest;

        options.ExpireTimeSpan = TimeSpan.FromHours(8);

        options.Events.OnRedirectToLogin = context =>
        {
            context.Response.StatusCode = 401;
            return Task.CompletedTask;
        };

        options.Events.OnRedirectToAccessDenied = context =>
        {
            context.Response.StatusCode = 403;
            return Task.CompletedTask;
        };
    });

builder.Services.AddAuthorization();

var app = builder.Build();

if (app.Environment.IsDevelopment())
{
    app.MapOpenApi();
}

var root = app.Environment.ContentRootPath;

var assetsPath = Path.Combine(root, "assets");

if (Directory.Exists(assetsPath))
{
    app.UseStaticFiles(new StaticFileOptions
    {
        FileProvider = new PhysicalFileProvider(assetsPath),
        RequestPath = "/assets"
    });
}

app.UseAuthentication();
app.UseAuthorization();

app.MapControllers();

app.MapGet("/", () =>
    Results.Redirect("/login/Login.html"));

// Trang đăng nhập
app.MapGet("/login/{page}.html", (string page) =>
    {
        if (!ValidPage(page))
            return Results.NotFound();

        var path = Path.Combine(root, "views", "login", page + ".html");

        return HtmlFile(path);
    });

// =====================================
// ADMIN ROUTES
// =====================================

app.MapGet("/admin/{page}.html", (string page, HttpContext context) =>
{
    if (!ValidPage(page))
        return Results.NotFound();

    var path = Path.Combine(
        root,
        "views",
        "admin",
        page + ".html"
    );

    if (string.Equals(page, "demerits", StringComparison.OrdinalIgnoreCase) ||
        string.Equals(page, "overview", StringComparison.OrdinalIgnoreCase) ||
        string.Equals(page, "driver-detail", StringComparison.OrdinalIgnoreCase) ||
        string.Equals(page, "vehicle-detail", StringComparison.OrdinalIgnoreCase) ||
        string.Equals(page, "payroll", StringComparison.OrdinalIgnoreCase))
        context.Response.Headers.CacheControl = "private, no-store";

    return HtmlFile(path);
})
.RequireAuthorization(
    new AuthorizeAttribute { Roles = "Admin" }
);

// Trang Driver: yêu cầu đăng nhập đúng vai trò
app.MapGet("/driver/{page}.html",
    (string page, HttpContext context) =>
{
    if (!ValidPage(page))
        return Results.NotFound();

    var path = Path.Combine(root, "views", "driver", page + ".html");
    if (string.Equals(page, "driver-demerits", StringComparison.OrdinalIgnoreCase))
        context.Response.Headers.CacheControl = "private, no-store";

    return HtmlFile(path);
})
.RequireAuthorization(new AuthorizeAttribute { Roles = "Driver" });

app.MapGet("/db-test", async () =>
{
    try
    {
        var db = new Database();

        await using var conn = db.GetConnection();
        await conn.OpenAsync();

        await using var cmd =
            new MySqlCommand("SELECT DATABASE()", conn);

        var name = await cmd.ExecuteScalarAsync();

        return Results.Ok(new
        {
            success = true,
            database = name
        });
    }
    catch
    {
        return Results.Problem(
            "Không thể kết nối MySQL. Kiểm tra cấu hình database."
        );
    }
})
.RequireAuthorization(
    new AuthorizeAttribute { Roles = "Admin" }
);


app.Run();

static bool ValidPage(string page)
{
    return !string.IsNullOrWhiteSpace(page)
        && page != "."
        && page != ".."
        && page.All(c =>
            char.IsLetterOrDigit(c) || c == '-' || c == '_');
}

static IResult HtmlFile(string path)
{
    if (!File.Exists(path))
        return Results.NotFound("Không tìm thấy trang HTML.");

    return Results.File(path, "text/html");
}
