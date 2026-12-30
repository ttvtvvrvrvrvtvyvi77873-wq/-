#include <cassert>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>

#include "config_store.hpp"
#include "json_mini.hpp"
#include "theme.hpp"

int main() {
    using namespace cerberus;
    namespace fs = std::filesystem;

    // 1. Тест тем (светлая/тёмная) и новых цветов палитры v4.1
    assert(parse_theme("dark") == ThemeMode::Dark);
    assert(parse_theme("DARK") == ThemeMode::Dark);
    assert(parse_theme("light") == ThemeMode::Light);
    assert(parse_theme("unknown") == ThemeMode::Light);
    assert(toggle_theme_mode(ThemeMode::Dark) == ThemeMode::Light);
    assert(toggle_theme_mode(ThemeMode::Light) == ThemeMode::Dark);

    const auto dark_p = get_theme_palette(ThemeMode::Dark);
    const auto light_p = get_theme_palette(ThemeMode::Light);
    assert(dark_p.use_dark_titlebar == true);
    assert(light_p.use_dark_titlebar == false);
    assert(parse_theme("") == ThemeMode::Dark);
    assert(parse_theme("invalid") == ThemeMode::Dark);
    assert(parse_theme("light") == ThemeMode::Light);
    assert(dark_p.window_bg.r != light_p.window_bg.r);
    assert(dark_p.sidebar_bg.r != light_p.sidebar_bg.r);
    assert(dark_p.border_active.g > 200);

    assert(build_app_url(5000, "/camera.html", ThemeMode::Dark) ==
           "http://127.0.0.1:5000/camera.html?theme=dark");
    assert(build_app_url(8080, "people.html", ThemeMode::Light) ==
           "http://127.0.0.1:8080/people.html?theme=light");

    // 2. Тест сохранения/загрузки cerberus_app.ini (включая camera_index и threshold_pct)
    const fs::path tmp_dir = fs::temp_directory_path() / "cerberus_cpp_test_dir";
    fs::remove_all(tmp_dir);
    fs::create_directories(tmp_dir / "cpp_app" / "build");
    fs::create_directories(tmp_dir / "cpp_app" / "scripts");

    const fs::path ini = tmp_dir / "cerberus_app.ini";
    AppConfig cfg;
    cfg.theme = ThemeMode::Light;
    cfg.port = 5055;
    cfg.camera_index = 2;
    cfg.threshold_pct = 84;
    cfg.auto_open_ui = false;
    cfg.skip_warmup = true;
    assert(save_app_config(ini, cfg));

    const AppConfig loaded = load_app_config(ini);
    assert(loaded.theme == ThemeMode::Light);
    assert(loaded.port == 5055);
    assert(loaded.camera_index == 2);
    assert(loaded.threshold_pct == 84);
    assert(loaded.auto_open_ui == false);
    assert(loaded.skip_warmup == true);

    // 3. Тест поиска корня репозитория (из вложенной папки cpp_app/build по ml_worker.py)
    {
        std::ofstream(tmp_dir / "cpp_app" / "scripts" / "ml_worker.py") << "# worker\n";
    }
    const fs::path found_root = find_project_root(tmp_dir / "cpp_app" / "build");
    assert(fs::equivalent(found_root, tmp_dir));

    // 4. Тест фильтрации фейковой Windows Store заглушки python.exe
    assert(is_windows_store_stub("C:\\Users\\User\\AppData\\Local\\Microsoft\\WindowsApps\\python.exe") == true);
    assert(is_windows_store_stub("C:\\Users\\User\\AppData\\Local\\Programs\\Python\\Python312\\python.exe") == false);
    assert(is_windows_store_stub("C:\\Windows\\py.exe") == false);

    // 5. Тест проверки ответа /api/health
    assert(is_health_json_ok("{\"status\": \"ok\", \"service\": \"Cerberus\"}") == true);
    assert(is_health_json_ok("{\"status\": \"error\"}") == false);

    // 6. Тест встроенного JSON-парсера json_mini.hpp (обмен командами с ml_worker.py)
    assert(json_escape("Иван \"Петров\"\nC:\\foto\\a.jpg") == "Иван \\\"Петров\\\"\\nC:\\\\foto\\\\a.jpg");

    const std::string status_json =
        "{\"event\":\"status\",\"python_version\":\"3.12.4\",\"cv2_ok\":true,\"ml_ok\":false,\"people_count\":12,\"inside_count\":5}";
    assert(json_get_string(status_json, "event") == "status");
    assert(json_get_string(status_json, "python_version") == "3.12.4");
    assert(json_get_bool(status_json, "cv2_ok") == true);
    assert(json_get_bool(status_json, "ml_ok", true) == false);
    assert(json_get_int(status_json, "people_count") == 12);
    assert(json_get_int(status_json, "inside_count") == 5);
    assert(json_get_int(status_json, "missing_key", -7) == -7);

    const std::string access_request_json =
        "{\"requested_permissions\":[\"camera:view\",\"attendance:read_self\"]}";
    const auto requested_permissions = json_get_string_array(access_request_json, "requested_permissions");
    assert(requested_permissions.size() == 2);
    assert(requested_permissions[0] == "camera:view");
    assert(requested_permissions[1] == "attendance:read_self");

    const std::string list_json =
        "{\"event\":\"people_list\",\"items\":["
        "{\"id\":1,\"name\":\"Иван Петров\",\"group\":\"10А\",\"active\":true,\"photo_count\":2,\"photo_path\":\"C:\\\\Users\\\\Александр\\\\photos\\\\person_1.jpg\",\"last_seen\":\"12:08:15\",\"is_inside\":true,\"last_action\":\"Зашёл\"},"
        "{\"id\":2,\"name\":\"Мария Соколова\",\"group\":\"11Б\",\"active\":true,\"photo_count\":1,\"photo_path\":\"\",\"last_seen\":\"13:45:00\",\"is_inside\":false,\"last_action\":\"Ушёл\"}"
        "]}";
    const auto items = json_get_object_array(list_json, "items");
    assert(items.size() == 2);
    assert(json_get_int(items[0], "id") == 1);
    assert(json_get_string(items[0], "name") == "Иван Петров");
    assert(json_get_bool(items[0], "active") == true);
    assert(json_get_string(items[0], "photo_path") == "C:\\Users\\Александр\\photos\\person_1.jpg");
    assert(json_get_string(items[0], "last_seen") == "12:08:15");
    assert(json_get_bool(items[0], "is_inside") == true);
    assert(json_get_string(items[0], "last_action") == "Зашёл");
    assert(json_get_int(items[1], "id") == 2);
    assert(json_get_string(items[1], "group") == "11Б");
    assert(json_get_bool(items[1], "is_inside", true) == false);
    assert(json_get_string(items[1], "last_action") == "Ушёл");

    // 7. Тест HiDPI-масштабирования (100% / 125% / 150% 2K / 200% 4K)
    assert(compute_dpi_scale(96) == 1.0f);
    assert(compute_dpi_scale(144) == 1.5f);
    assert(compute_dpi_scale(192) == 2.0f);
    assert(compute_dpi_scale(0) == 1.0f);
    assert(scale_dip_px(1120.0f, 1.5f) == 1680);
    assert(scale_dip_px(700.0f, 1.5f) == 1050);
    assert(scale_dip_px(44.0f, 1.5f) == 66);
    assert(unscale_px_dip(1680, 1.5f) == 1120.0f);

    // 8. Тест Control Plane v5.0 JSON (double метрики CPU/RAM и вложенный vault_status.data)
    const std::string health_json =
        "{\"event\":\"status\",\"web_running\":true,\"db_backend\":\"yandex_ydb\",\"cpu_pct\":14.5,\"ram_pct\":42.8,\"disk_free_gb\":120.4}";
    assert(json_get_bool(health_json, "web_running") == true);
    assert(json_get_string(health_json, "db_backend") == "yandex_ydb");
    assert(json_get_double(health_json, "cpu_pct") > 14.0 && json_get_double(health_json, "cpu_pct") < 15.0);
    assert(json_get_double(health_json, "ram_pct") > 42.0 && json_get_double(health_json, "ram_pct") < 43.0);

    const std::string vault_json =
        "{\"event\":\"vault_status\",\"data\":{\"DB_BACKEND\":\"yandex_ydb\",\"aes_configured\":\"1\",\"FACECORE_AES_KEY\":\"••••abcd\"}}";
    const std::string vault_data = json_get_object(vault_json, "data");
    assert(!vault_data.empty());
    assert(json_get_string(vault_data, "DB_BACKEND") == "yandex_ydb");
    assert(json_get_string(vault_data, "aes_configured") == "1");
    assert(json_get_string(vault_data, "FACECORE_AES_KEY") == "••••abcd");

    fs::remove_all(tmp_dir);
    std::cout << "OK: all Cerberus C++17 v5.0 Control Plane, JSON & HiDPI unit tests passed!\n";
    return 0;
}
