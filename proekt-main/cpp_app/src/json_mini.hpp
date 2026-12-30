/**
 * Лёгкий парсер и генератор JSON на чистом C++17 без внешних библиотек (`cpp_app/src/json_mini.hpp`).
 * ===================================================================================================
 *
 * Зачем нужен:
 * `Cerberus.exe` общается с `cpp_app/scripts/ml_worker.py` по трубе (stdin/stdout) простыми
 * JSON-строками. Этот компактный заголовок позволяет безопасно экранировать строки и разбирать
 * плоские JSON-объекты и массивы объектов (`items: [...]`) без подключения сторонних библиотек.
 */

#pragma once

#include <cctype>
#include <cstdint>
#include <cstdio>
#include <string>
#include <vector>
#include <utility>

namespace cerberus {

inline std::string json_escape(const std::string& s) {
    std::string out;
    out.reserve(s.size() + 8);
    for (unsigned char c : s) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned>(c));
                    out += buf;
                } else {
                    out.push_back(static_cast<char>(c));
                }
        }
    }
    return out;
}

inline size_t json_find_value_start(const std::string& obj, const std::string& key) {
    const std::string needle = "\"" + key + "\"";
    size_t pos = 0;
    bool in_str = false;
    int depth = 0;

    while (pos < obj.size()) {
        const char c = obj[pos];
        if (c == '"' && (pos == 0 || obj[pos - 1] != '\\')) {
            if (!in_str && depth == 1 && obj.compare(pos, needle.size(), needle) == 0) {
                size_t after = pos + needle.size();
                while (after < obj.size() && std::isspace(static_cast<unsigned char>(obj[after]))) ++after;
                if (after < obj.size() && obj[after] == ':') {
                    ++after;
                    while (after < obj.size() && std::isspace(static_cast<unsigned char>(obj[after]))) ++after;
                    return after;
                }
            }
            in_str = !in_str;
        } else if (!in_str) {
            if (c == '{' || c == '[') ++depth;
            else if (c == '}' || c == ']') --depth;
        }
        ++pos;
    }
    return std::string::npos;
}

inline std::string json_get_string(const std::string& obj, const std::string& key, const std::string& def = "") {
    size_t pos = json_find_value_start(obj, key);
    if (pos == std::string::npos || pos >= obj.size() || obj[pos] != '"') {
        return def;
    }
    ++pos;
    std::string out;
    while (pos < obj.size()) {
        char c = obj[pos++];
        if (c == '"') return out;
        if (c == '\\' && pos < obj.size()) {
            char esc = obj[pos++];
            switch (esc) {
                case '"': out.push_back('"'); break;
                case '\\': out.push_back('\\'); break;
                case '/': out.push_back('/'); break;
                case 'n': out.push_back('\n'); break;
                case 'r': out.push_back('\r'); break;
                case 't': out.push_back('\t'); break;
                default: out.push_back(esc); break;
            }
        } else {
            out.push_back(c);
        }
    }
    return def;
}

inline std::vector<std::string> json_get_string_array(const std::string& obj, const std::string& key) {
    std::vector<std::string> result;
    size_t pos = json_find_value_start(obj, key);
    if (pos == std::string::npos || pos >= obj.size() || obj[pos] != '[') return result;
    ++pos;
    while (pos < obj.size()) {
        while (pos < obj.size() && (std::isspace(static_cast<unsigned char>(obj[pos])) || obj[pos] == ',')) ++pos;
        if (pos >= obj.size() || obj[pos] == ']') break;
        if (obj[pos] != '"') return {};
        ++pos;
        std::string value;
        bool closed = false;
        while (pos < obj.size()) {
            char ch = obj[pos++];
            if (ch == '"') { closed = true; break; }
            if (ch == '\\' && pos < obj.size()) {
                char esc = obj[pos++];
                switch (esc) {
                    case '"': value.push_back('"'); break;
                    case '\\': value.push_back('\\'); break;
                    case '/': value.push_back('/'); break;
                    case 'n': value.push_back('\n'); break;
                    case 'r': value.push_back('\r'); break;
                    case 't': value.push_back('\t'); break;
                    default: value.push_back(esc); break;
                }
            } else value.push_back(ch);
        }
        if (!closed) return {};
        result.push_back(std::move(value));
    }
    return result;
}

inline int json_get_int(const std::string& obj, const std::string& key, int def = 0) {
    size_t pos = json_find_value_start(obj, key);
    if (pos == std::string::npos || pos >= obj.size()) return def;
    size_t end = pos;
    if (obj[end] == '-') ++end;
    while (end < obj.size() && std::isdigit(static_cast<unsigned char>(obj[end]))) ++end;
    if (end == pos) return def;
    try {
        return std::stoi(obj.substr(pos, end - pos));
    } catch (...) {
        return def;
    }
}

inline bool json_get_bool(const std::string& obj, const std::string& key, bool def = false) {
    size_t pos = json_find_value_start(obj, key);
    if (pos == std::string::npos || pos >= obj.size()) return def;
    if (obj.compare(pos, 4, "true") == 0) return true;
    if (obj.compare(pos, 5, "false") == 0) return false;
    return def;
}

inline double json_get_double(const std::string& obj, const std::string& key, double def = 0.0) {
    size_t pos = json_find_value_start(obj, key);
    if (pos == std::string::npos || pos >= obj.size()) return def;
    size_t end = pos;
    if (obj[end] == '-') ++end;
    bool seen_dot = false;
    while (end < obj.size()) {
        const char ch = obj[end];
        if (std::isdigit(static_cast<unsigned char>(ch))) {
            ++end;
        } else if (ch == '.' && !seen_dot) {
            seen_dot = true;
            ++end;
        } else {
            break;
        }
    }
    if (end == pos) return def;
    try {
        return std::stod(obj.substr(pos, end - pos));
    } catch (...) {
        return def;
    }
}

/** Извлекает вложенный JSON-объект по ключу (например, `"data": {...}`). */
inline std::string json_get_object(const std::string& obj, const std::string& key) {
    size_t pos = json_find_value_start(obj, key);
    if (pos == std::string::npos || pos >= obj.size() || obj[pos] != '{') {
        return "";
    }
    const size_t start = pos;
    bool in_str = false;
    int depth = 0;
    while (pos < obj.size()) {
        const char c = obj[pos];
        if (c == '"' && (pos == 0 || obj[pos - 1] != '\\')) {
            in_str = !in_str;
        } else if (!in_str) {
            if (c == '{') ++depth;
            else if (c == '}') {
                --depth;
                if (depth == 0) {
                    return obj.substr(start, pos - start + 1);
                }
            }
        }
        ++pos;
    }
    return "";
}

/** Извлекает массив JSON-объектов по ключу (например, `"items": [{...}, {...}]`). */
inline std::vector<std::string> json_get_object_array(const std::string& obj, const std::string& key) {
    std::vector<std::string> result;
    size_t pos = json_find_value_start(obj, key);
    if (pos == std::string::npos || pos >= obj.size() || obj[pos] != '[') {
        return result;
    }
    ++pos;
    bool in_str = false;
    int brace_depth = 0;
    size_t item_start = std::string::npos;

    while (pos < obj.size()) {
        const char c = obj[pos];
        if (c == '"' && (pos == 0 || obj[pos - 1] != '\\')) {
            in_str = !in_str;
        } else if (!in_str) {
            if (c == ']' && brace_depth == 0) {
                break;
            }
            if (c == '{') {
                if (brace_depth == 0) item_start = pos;
                ++brace_depth;
            } else if (c == '}') {
                --brace_depth;
                if (brace_depth == 0 && item_start != std::string::npos) {
                    result.push_back(obj.substr(item_start, pos - item_start + 1));
                    item_start = std::string::npos;
                }
            }
        }
        ++pos;
    }
    return result;
}

}  // namespace cerberus
