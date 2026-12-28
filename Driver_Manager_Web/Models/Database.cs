
using Microsoft.Extensions.Configuration;
using MySqlConnector;

namespace Driver_Manager_Web.Models
{
    public class Database
    {
        private const string FallbackConnectionString =
            "Server=127.0.0.1;" +
            "Port=3306;" +
            "Database=driverwebdb;" +
            "User ID=root;" +
            "Password=;" +
            "CharSet=utf8mb4;";

        private static string _configuredConnectionString = FallbackConnectionString;

        public static void Configure(IConfiguration configuration)
        {
            string? connStr = configuration.GetConnectionString("DefaultConnection");
            if (!string.IsNullOrWhiteSpace(connStr))
                _configuredConnectionString = connStr;
        }

        public MySqlConnection GetConnection()
        {
            return new MySqlConnection(_configuredConnectionString);
        }
    }
}
