using System.Security.Claims;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Authentication.Cookies;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using MySqlConnector;
using Driver_Manager_Web.Models;

namespace Driver_Manager_Web.Controllers;

[ApiController]
[Route("api/auth")]
public class AuthController : ControllerBase
{
    private readonly Database _db = new();

    public record LoginRequest(string Username, string Password);
    public record ChangePasswordRequest(string CurrentPassword, string NewPassword, string? ConfirmPassword);

    [HttpPost("login")]
    [AllowAnonymous]
    public async Task<IActionResult> Login(LoginRequest request)
    {
        if (string.IsNullOrWhiteSpace(request.Username) ||
            string.IsNullOrWhiteSpace(request.Password))
            return BadRequest(new { message = "Nhập tài khoản và mật khẩu." });

        await using var conn = _db.GetConnection();
        await conn.OpenAsync();

        const string sql = """
            SELECT a.id, a.username, a.password_hash,
                   d.id AS driver_id
            FROM accounts a
            LEFT JOIN drivers d ON d.id = a.id
            WHERE a.username = @username
            LIMIT 1
            """;

        await using var cmd = new MySqlCommand(sql, conn);
        cmd.Parameters.AddWithValue("@username", request.Username.Trim());

        await using var reader = await cmd.ExecuteReaderAsync();

        if (!await reader.ReadAsync())
            return Unauthorized(new { message = "Sai tài khoản hoặc mật khẩu." });

        string id = reader.GetString("id");
        string username = reader.GetString("username");
        string hash = reader.GetString("password_hash");
        bool isDriver = !reader.IsDBNull(reader.GetOrdinal("driver_id"));

        bool valid;
        try
        {
            valid = BCrypt.Net.BCrypt.Verify(request.Password, hash);
        }
        catch
        {
            valid = false;
        }

        if (!valid)
            return Unauthorized(new { message = "Sai tài khoản hoặc mật khẩu." });

        // Không cho phép tài khoản mã TX-* chưa có hồ sơ drivers trở thành Admin.
        if (!isDriver && id.StartsWith("TX-", StringComparison.OrdinalIgnoreCase))
            return Unauthorized(new { message = "Tài khoản tài xế chưa có hồ sơ hợp lệ." });

        string role = isDriver ? "Driver" : "Admin";

        var claims = new List<Claim>
        {
            new(ClaimTypes.NameIdentifier, id),
            new(ClaimTypes.Name, username),
            new(ClaimTypes.Role, role)
        };

        var identity = new ClaimsIdentity(
            claims,
            CookieAuthenticationDefaults.AuthenticationScheme
        );

        await HttpContext.SignInAsync(
            CookieAuthenticationDefaults.AuthenticationScheme,
            new ClaimsPrincipal(identity),
            new AuthenticationProperties
            {
                IsPersistent = false,
                ExpiresUtc = DateTimeOffset.UtcNow.AddHours(8)
            }
        );

        return Ok(new
        {
            id,
            username,
            role,
            redirectUrl = isDriver
                ? "/driver/index.html"
                : "/admin/index.html"
        });
    }

    [HttpGet("me")]
    [Authorize]
    public IActionResult Me()
    {
        return Ok(new
        {
            id = User.FindFirstValue(ClaimTypes.NameIdentifier),
            username = User.Identity?.Name,
            role = User.FindFirstValue(ClaimTypes.Role)
        });
    }

    [HttpPost("logout")]
    [Authorize]
    public async Task<IActionResult> Logout()
    {
        await HttpContext.SignOutAsync(
            CookieAuthenticationDefaults.AuthenticationScheme
        );

        return Ok(new { message = "Đăng xuất thành công." });
    }

    [HttpPost("change-password")]
    [Authorize]
    public async Task<IActionResult> ChangePassword(ChangePasswordRequest request)
    {
        string? accountId = User.FindFirstValue(ClaimTypes.NameIdentifier);
        if (string.IsNullOrWhiteSpace(accountId))
            return Unauthorized(new { message = "Phiên đăng nhập không hợp lệ." });

        if (string.IsNullOrEmpty(request.CurrentPassword) ||
            string.IsNullOrEmpty(request.NewPassword))
            return BadRequest(new { message = "Vui lòng nhập đầy đủ thông tin." });

        if (string.IsNullOrWhiteSpace(request.NewPassword) ||
            request.NewPassword.Length < 8 ||
            System.Text.Encoding.UTF8.GetByteCount(request.NewPassword) > 72)
            return BadRequest(new { message = "Mật khẩu mới phải có ít nhất 8 ký tự và tối đa 72 byte UTF-8." });

        if (request.ConfirmPassword != null && request.NewPassword != request.ConfirmPassword)
            return BadRequest(new { message = "Mật khẩu xác nhận không khớp." });

        if (request.CurrentPassword == request.NewPassword)
            return BadRequest(new { message = "Mật khẩu mới phải khác mật khẩu hiện tại." });

        await using var conn = _db.GetConnection();
        await conn.OpenAsync();

        const string selectSql = "SELECT password_hash FROM accounts WHERE id = @id LIMIT 1";
        await using var selectCmd = new MySqlCommand(selectSql, conn);
        selectCmd.Parameters.AddWithValue("@id", accountId);

        object? hashObj = await selectCmd.ExecuteScalarAsync();
        if (hashObj == null || hashObj == DBNull.Value)
            return NotFound(new { message = "Không tìm thấy tài khoản." });

        string currentHash = hashObj.ToString() ?? "";
        bool valid;
        try
        {
            valid = BCrypt.Net.BCrypt.Verify(request.CurrentPassword, currentHash);
        }
        catch
        {
            valid = false;
        }

        if (!valid)
            return BadRequest(new { message = "Mật khẩu hiện tại không đúng." });

        string newHash = BCrypt.Net.BCrypt.HashPassword(request.NewPassword);
        const string updateSql = "UPDATE accounts SET password_hash = @hash WHERE id = @id";
        await using var updateCmd = new MySqlCommand(updateSql, conn);
        updateCmd.Parameters.AddWithValue("@hash", newHash);
        updateCmd.Parameters.AddWithValue("@id", accountId);
        await updateCmd.ExecuteNonQueryAsync();

        await HttpContext.SignOutAsync(
            CookieAuthenticationDefaults.AuthenticationScheme
        );

        return Ok(new { message = "Đổi mật khẩu thành công!" });
    }
}
