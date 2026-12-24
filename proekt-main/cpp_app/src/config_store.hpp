/**
 * Поиск папки проекта, настоящего Python на Windows и сохранение настроек (`cpp_app/src/config_store.hpp`).
 * ==========================================================================================================
 *
 * Что важно для Windows:
 * - Автоматически игнорирует пустую заглушку `Microsoft\WindowsApps\python.exe` (из-за которой
 *   запуск Python часто выдавал ошибку или открывал Microsoft Store!).
 * - Ищет настоящий Python в `.venv`, `venv`, `PATH`, `%LOCALAPPDATA%\Programs\Python\Python3*`,
 *   `C:\Python3*`, а также системный `C:\Windows\py.exe`.
 */

#pragma once

#include <algorithm>
#include <cctype>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#include "theme.hpp"

#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#endif

namespace faceaccess {

namespace fs = std::filesystem;

struct AppConfig {
    ThemeMode theme = ThemeMode::Dark;
    int port = 5000;
    int camera_index = 0;
    int threshold_pct = 68;
    bool auto_open_ui = false;
    bool skip_warmup = false;
};

inline std::string trim_copy(const std::string& s) {
    const auto start = s.find_first_not_of(" \t\r\n");
    if (start == std::string::npos) return "";
    const auto end = s.find_last_not_of(" \t\r\n");
    return s.substr(start, end - start + 1);
}

inline AppConfig load_app_config(const fs::path& ini_path) {
    AppConfig cfg;
    std::ifstream in(ini_path);
    if (!in.is_open()) {
        return cfg;
    }
    std::string line;
    while (std::getline(in, line)) {
        const auto clean = trim_copy(line);
        if (clean.empty() || clean[0] == '#' || clean[0] == ';') continue;
        const auto eq = clean.find('=');
        if (eq == std::string::npos) continue;
        const auto key = trim_copy(clean.substr(0, eq));
        const auto val = trim_copy(clean.substr(eq + 1));

        if (key == "theme") {
            cfg.theme = parse_theme(val);
        } else if (key == "port") {
            try {
                const int p = std::stoi(val);
                if (p >= 1024 && p <= 65535) cfg.port = p;
            } catch (...) {
            }
        } else if (key == "camera_index") {
            try {
                const int idx = std::stoi(val);
                if (idx >= 0 && idx <= 8) cfg.camera_index = idx;
            } catch (...) {
            }
        } else if (key == "threshold_pct") {
            try {
                const int thr = std::stoi(val);
                if (thr >= 45 && thr <= 96) cfg.threshold_pct = thr;
            } catch (...) {
            }
        } else if (key == "auto_open_ui") {
            cfg.auto_open_ui = (val == "1" || val == "true");
        } else if (key == "skip_warmup") {
            cfg.skip_warmup = (val == "1" || val == "true");
        }
    }
    return cfg;
}

inline bool save_app_config(const fs::path& ini_path, const AppConfig& cfg) {
    std::error_code ec;
    if (ini_path.has_parent_path()) {
        fs::create_directories(ini_path.parent_path(), ec);
    }
    std::ofstream out(ini_path, std::ios::trunc);
    if (!out.is_open()) {
        return false;
    }
    out << "# FaceAccess Desktop (C++17) configuration\n";
    out << "theme=" << theme_to_string(cfg.theme) << "\n";
    out << "port=" << cfg.port << "\n";
    out << "camera_index=" << cfg.camera_index << "\n";
    out << "threshold_pct=" << cfg.threshold_pct << "\n";
    out << "auto_open_ui=" << (cfg.auto_open_ui ? "true" : "false") << "\n";
    out << "skip_warmup=" << (cfg.skip_warmup ? "true" : "false") << "\n";
    return out.good();
}

/**
 * Идёт вверх по дереву папок (до 5 уровней), пока не найдёт корень проекта
 * (`cpp_app/scripts/ml_worker.py`, `run.py` или `backend/app.py`).
 */
inline fs::path find_project_root(const fs::path& start_dir) {
    std::error_code ec;
    fs::path cur = fs::weakly_canonical(start_dir, ec);
    if (ec || cur.empty()) {
        cur = start_dir;
    }
    for (int depth = 0; depth < 6; ++depth) {
        if (fs::exists(cur / "cpp_app" / "scripts" / "ml_worker.py", ec) ||
            fs::exists(cur / "run.py", ec) ||
            fs::exists(cur / "backend" / "app.py", ec)) {
            return cur;
        }
        if (!cur.has_parent_path() || cur == cur.parent_path()) {
            break;
        }
        cur = cur.parent_path();
    }
    return start_dir;
}

inline bool is_windows_store_stub(const std::string& path_str) {
    std::string lower = path_str;
    std::transform(lower.begin(), lower.end(), lower.begin(), [](unsigned char c) {
        return static_cast<char>(std::tolower(c));
    });
    return lower.find("windowsapps") != std::string::npos;
}

/**
 * Находит настоящий рабочий интерпретатор Python на Windows / Linux / macOS.
 */
inline std::string find_python_executable(const fs::path& project_root) {
    std::error_code ec;
#ifdef _WIN32
    // 1. Локальное виртуальное окружение проекта
    const std::vector<fs::path> venv_candidates = {
        project_root / ".venv" / "Scripts" / "python.exe",
        project_root / "venv" / "Scripts" / "python.exe",
        project_root / "env" / "Scripts" / "python.exe",
    };
    for (const auto& c : venv_candidates) {
        if (fs::is_regular_file(c, ec)) {
            return c.string();
        }
    }

    // 2. Поиск в PATH через SearchPathW (исключая фейковую заглушку Microsoft Store WindowsApps!)
    char found_buf[MAX_PATH]{};
    if (SearchPathA(nullptr, "python.exe", nullptr, MAX_PATH, found_buf, nullptr) > 0) {
        std::string path_s(found_buf);
        if (!is_windows_store_stub(path_s) && fs::is_regular_file(path_s, ec)) {
            return path_s;
        }
    }

    // 3. Стандартные папки установки Python на Windows
    std::vector<fs::path> std_candidates;
    if (const char* local_app = std::getenv("LOCALAPPDATA")) {
        const fs::path py_base = fs::path(local_app) / "Programs" / "Python";
        for (const char* ver : {"Python313", "Python312", "Python311", "Python310", "Python39"}) {
            std_candidates.push_back(py_base / ver / "python.exe");
        }
    }
    for (const char* ver : {"Python313", "Python312", "Python311", "Python310"}) {
        std_candidates.push_back(fs::path("C:\\") / ver / "python.exe");
    }
    for (const auto& c : std_candidates) {
        if (fs::is_regular_file(c, ec)) {
            return c.string();
        }
    }

    // 4. Системный лаунчер py.exe (ставится вместе с официальным установщиком python.org)
    if (SearchPathA(nullptr, "py.exe", nullptr, MAX_PATH, found_buf, nullptr) > 0) {
        return std::string(found_buf);
    }
    if (fs::is_regular_file("C:\\Windows\\py.exe", ec)) {
        return "C:\\Windows\\py.exe";
    }
    return "python.exe";
#else
    const std::vector<fs::path> candidates = {
        project_root / ".venv" / "bin" / "python3",
        project_root / ".venv" / "bin" / "python",
        project_root / "venv" / "bin" / "python3",
        project_root / "venv" / "bin" / "python",
    };
    for (const auto& c : candidates) {
        if (fs::is_regular_file(c, ec)) {
            return c.string();
        }
    }
    return "python3";
#endif
}

inline bool is_health_json_ok(const std::string& body) {
    return body.find("\"status\"") != std::string::npos && body.find("\"ok\"") != std::string::npos;
}

}  // namespace faceaccess
