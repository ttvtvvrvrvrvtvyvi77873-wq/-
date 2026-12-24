/**
 * C++17 двусторонний мост к Python ML-воркеру (`cpp_app/src/python_bridge.hpp`).
 * ===============================================================================
 *
 * Как работает связь C++ <-> Python БЕЗ открытия браузера/сайта:
 * - C++ запускает `cpp_app/scripts/ml_worker.py` в скрытом фоновом процессе
 *   (с привязкой к Windows Job Object — гарантированно закрывается вместе с окном).
 * - Команды (`start_camera`, `add_person`, `list_people`, `list_journal`, `export_csv`,
 *   `install_deps`) летят в Python через `stdin` в формате JSON-строк.
 * - Python мгновенно отвечает через `stdout` событиями (`status`, `frame`, `people_list`,
 *   `journal_list`, `toast`, `log`) — и C++ сразу плавно перерисовывает окно!
 */

#pragma once

#include <atomic>
#include <filesystem>
#include <functional>
#include <mutex>
#include <string>
#include <thread>

#include "config_store.hpp"

namespace faceaccess {

class PythonBridge {
public:
    using EventCallback = std::function<void(const std::string& json_line)>;

    explicit PythonBridge(std::filesystem::path project_root);
    ~PythonBridge();

    PythonBridge(const PythonBridge&) = delete;
    PythonBridge& operator=(const PythonBridge&) = delete;

    /** Запускает фоновый Python ML-воркер (`cpp_app/scripts/ml_worker.py`). */
    bool start_worker(EventCallback on_event);

    /** Отправляет одну JSON-команду в stdin воркера. */
    bool send_command(const std::string& json_line);

    /** Аккуратно останавливает дочерний Python-процесс. */
    void stop_worker();

    bool is_running() const { return running_.load(); }
    std::string python_path() const { return python_exe_; }
    std::string last_error() const { return last_error_; }
    std::filesystem::path project_root() const { return project_root_; }

private:
    std::filesystem::path project_root_;
    std::string python_exe_;
    std::string last_error_;
    std::atomic<bool> running_{false};
    std::mutex proc_mutex_;
    std::mutex write_mutex_;
    std::thread read_thread_;

#ifdef _WIN32
    void* process_handle_ = nullptr;
    void* job_handle_ = nullptr;
    void* stdin_write_pipe_ = nullptr;
    void* stdout_read_pipe_ = nullptr;
#else
    int child_pid_ = -1;
    int stdin_fd_ = -1;
    int stdout_fd_ = -1;
#endif
};

}  // namespace faceaccess
