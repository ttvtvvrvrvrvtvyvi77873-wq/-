/**
 * Реализация двустороннего C++17 моста к `ml_worker.py` (`cpp_app/src/python_bridge.cpp`).
 * =========================================================================================
 */

#include "python_bridge.hpp"

#include <algorithm>
#include <cctype>
#include <cstring>
#include <vector>

#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#else
#include <csignal>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace faceaccess {

namespace {

#ifdef _WIN32
std::wstring utf8_to_wide_local(const std::string& utf8) {
    if (utf8.empty()) return L"";
    const int size = MultiByteToWideChar(CP_UTF8, 0, utf8.c_str(), -1, nullptr, 0);
    if (size <= 1) return L"";
    std::wstring out(static_cast<size_t>(size - 1), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, utf8.c_str(), -1, out.data(), size);
    return out;
}

std::wstring quote_win_arg(const std::wstring& arg) {
    std::wstring out = L"\"";
    for (wchar_t c : arg) {
        if (c == L'"') out += L"\\\"";
        else out += c;
    }
    out += L"\"";
    return out;
}

bool ends_with_ci(const std::string& str, const std::string& suffix) {
    if (str.size() < suffix.size()) return false;
    std::string tail = str.substr(str.size() - suffix.size());
    std::transform(tail.begin(), tail.end(), tail.begin(), [](unsigned char c) {
        return static_cast<char>(std::tolower(c));
    });
    return tail == suffix;
}
#endif

}  // namespace

PythonBridge::PythonBridge(std::filesystem::path project_root)
    : project_root_(std::move(project_root)),
      python_exe_(find_python_executable(project_root_)) {}

PythonBridge::~PythonBridge() {
    stop_worker();
}

bool PythonBridge::start_worker(EventCallback on_event) {
    stop_worker();
    last_error_.clear();

    // Повторно ищем Python на случай, если только что создали .venv
    python_exe_ = find_python_executable(project_root_);

    const auto worker_py = project_root_ / "cpp_app" / "scripts" / "ml_worker.py";
    if (!std::filesystem::exists(worker_py)) {
        last_error_ = "Не найден файл cpp_app/scripts/ml_worker.py в папке проекта.";
        if (on_event) {
            on_event("{\"event\":\"log\",\"message\":\"[Ошибка] " + last_error_ + "\"}");
        }
        return false;
    }

#ifdef _WIN32
    SECURITY_ATTRIBUTES sa{};
    sa.nLength = sizeof(sa);
    sa.bInheritHandle = TRUE;

    HANDLE stdout_read = nullptr;
    HANDLE stdout_write = nullptr;
    HANDLE stdin_read = nullptr;
    HANDLE stdin_write = nullptr;

    if (!CreatePipe(&stdout_read, &stdout_write, &sa, 0)) {
        last_error_ = "CreatePipe(stdout) failed.";
        return false;
    }
    SetHandleInformation(stdout_read, HANDLE_FLAG_INHERIT, 0);

    if (!CreatePipe(&stdin_read, &stdin_write, &sa, 0)) {
        CloseHandle(stdout_read);
        CloseHandle(stdout_write);
        last_error_ = "CreatePipe(stdin) failed.";
        return false;
    }
    SetHandleInformation(stdin_write, HANDLE_FLAG_INHERIT, 0);

    // Если найден системный лаунчер py.exe, запускаем с флагом -3
    const bool is_py_launcher = ends_with_ci(python_exe_, "py.exe") || python_exe_ == "py";
    std::wstring exe_w = utf8_to_wide_local(python_exe_);
    std::wstring cmd = quote_win_arg(exe_w);
    if (is_py_launcher) {
        cmd += L" -3";
    }
    cmd += L" -u " + quote_win_arg(worker_py.wstring());

    SetEnvironmentVariableW(L"PYTHONIOENCODING", L"utf-8");
    SetEnvironmentVariableW(L"PYTHONUTF8", L"1");

    STARTUPINFOW si{};
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_HIDE;
    si.hStdInput = stdin_read;
    si.hStdOutput = stdout_write;
    si.hStdError = stdout_write;

    PROCESS_INFORMATION pi{};
    std::vector<wchar_t> cmd_buf(cmd.begin(), cmd.end());
    cmd_buf.push_back(L'\0');

    const std::wstring workdir = project_root_.wstring();
    const BOOL ok = CreateProcessW(
        nullptr,
        cmd_buf.data(),
        nullptr,
        nullptr,
        TRUE,
        CREATE_NO_WINDOW,
        nullptr,
        workdir.c_str(),
        &si,
        &pi);

    CloseHandle(stdout_write);
    CloseHandle(stdin_read);

    if (!ok) {
        const DWORD err = GetLastError();
        CloseHandle(stdout_read);
        CloseHandle(stdin_write);
        last_error_ = "Не удалось запустить Python (" + python_exe_ + "), код ошибки Win32: " + std::to_string(err) +
                      ". Установите Python 3.10+ с python.org (галочка Add to PATH).";
        if (on_event) {
            on_event("{\"event\":\"log\",\"message\":\"[Ошибка] " + last_error_ + "\"}");
        }
        return false;
    }

    HANDLE job = CreateJobObjectW(nullptr, nullptr);
    if (job) {
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION jeli{};
        jeli.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        SetInformationJobObject(job, JobObjectExtendedLimitInformation, &jeli, sizeof(jeli));
        AssignProcessToJobObject(job, pi.hProcess);
    }
    CloseHandle(pi.hThread);

    {
        std::lock_guard<std::mutex> lock(proc_mutex_);
        process_handle_ = pi.hProcess;
        job_handle_ = job;
        stdin_write_pipe_ = stdin_write;
        stdout_read_pipe_ = stdout_read;
        running_.store(true);
    }

    read_thread_ = std::thread([this, stdout_read, on_event]() {
        char buf[4096];
        DWORD bytes_read = 0;
        std::string partial;
        while (ReadFile(stdout_read, buf, sizeof(buf) - 1, &bytes_read, nullptr) && bytes_read > 0) {
            partial.append(buf, bytes_read);
            size_t pos = 0;
            while ((pos = partial.find('\n')) != std::string::npos) {
                std::string line = partial.substr(0, pos);
                if (!line.empty() && line.back() == '\r') line.pop_back();
                if (on_event && !line.empty()) on_event(line);
                partial.erase(0, pos + 1);
            }
        }
        if (on_event && !partial.empty()) on_event(partial);
        running_.store(false);
    });
    return true;
#else
    int in_pipe[2];
    int out_pipe[2];
    if (pipe(in_pipe) != 0) return false;
    if (pipe(out_pipe) != 0) {
        close(in_pipe[0]);
        close(in_pipe[1]);
        return false;
    }

    const pid_t pid = fork();
    if (pid < 0) {
        close(in_pipe[0]);
        close(in_pipe[1]);
        close(out_pipe[0]);
        close(out_pipe[1]);
        return false;
    }
    if (pid == 0) {
        dup2(in_pipe[0], STDIN_FILENO);
        dup2(out_pipe[1], STDOUT_FILENO);
        dup2(out_pipe[1], STDERR_FILENO);
        close(in_pipe[0]);
        close(in_pipe[1]);
        close(out_pipe[0]);
        close(out_pipe[1]);
        if (chdir(project_root_.c_str()) != 0) _exit(126);
        std::string script = worker_py.string();
        std::vector<char*> argv = {
            const_cast<char*>(python_exe_.c_str()),
            const_cast<char*>("-u"),
            const_cast<char*>(script.c_str()),
            nullptr,
        };
        execvp(python_exe_.c_str(), argv.data());
        _exit(127);
    }

    close(in_pipe[0]);
    close(out_pipe[1]);
    {
        std::lock_guard<std::mutex> lock(proc_mutex_);
        child_pid_ = static_cast<int>(pid);
        stdin_fd_ = in_pipe[1];
        stdout_fd_ = out_pipe[0];
        running_.store(true);
    }

    read_thread_ = std::thread([this, fd = out_pipe[0], on_event]() {
        char buf[4096];
        ssize_t n = 0;
        std::string partial;
        while ((n = read(fd, buf, sizeof(buf) - 1)) > 0) {
            partial.append(buf, static_cast<size_t>(n));
            size_t pos = 0;
            while ((pos = partial.find('\n')) != std::string::npos) {
                std::string line = partial.substr(0, pos);
                if (!line.empty() && line.back() == '\r') line.pop_back();
                if (on_event && !line.empty()) on_event(line);
                partial.erase(0, pos + 1);
            }
        }
        if (on_event && !partial.empty()) on_event(partial);
        running_.store(false);
    });
    return true;
#endif
}

bool PythonBridge::send_command(const std::string& json_line) {
    if (!running_.load()) return false;
    const std::string payload = json_line + "\n";
    std::lock_guard<std::mutex> wlock(write_mutex_);
#ifdef _WIN32
    HANDLE h_in = nullptr;
    {
        std::lock_guard<std::mutex> plock(proc_mutex_);
        h_in = static_cast<HANDLE>(stdin_write_pipe_);
    }
    if (!h_in) return false;
    DWORD written = 0;
    return WriteFile(h_in, payload.data(), static_cast<DWORD>(payload.size()), &written, nullptr) == TRUE;
#else
    int fd = -1;
    {
        std::lock_guard<std::mutex> plock(proc_mutex_);
        fd = stdin_fd_;
    }
    if (fd < 0) return false;
    return write(fd, payload.data(), payload.size()) == static_cast<ssize_t>(payload.size());
#endif
}

void PythonBridge::stop_worker() {
    if (running_.load()) {
        send_command("{\"cmd\":\"quit\"}");
    }
    running_.store(false);
#ifdef _WIN32
    HANDLE proc = nullptr;
    HANDLE job = nullptr;
    HANDLE h_in = nullptr;
    HANDLE h_out = nullptr;
    {
        std::lock_guard<std::mutex> lock(proc_mutex_);
        proc = static_cast<HANDLE>(process_handle_);
        job = static_cast<HANDLE>(job_handle_);
        h_in = static_cast<HANDLE>(stdin_write_pipe_);
        h_out = static_cast<HANDLE>(stdout_read_pipe_);
        process_handle_ = nullptr;
        job_handle_ = nullptr;
        stdin_write_pipe_ = nullptr;
        stdout_read_pipe_ = nullptr;
    }
    if (h_in) CloseHandle(h_in);
    if (proc) {
        if (WaitForSingleObject(proc, 800) == WAIT_TIMEOUT) {
            TerminateProcess(proc, 0);
        }
        CloseHandle(proc);
    }
    if (job) CloseHandle(job);
    if (h_out) CloseHandle(h_out);
#else
    int pid = -1;
    int fd_in = -1;
    int fd_out = -1;
    {
        std::lock_guard<std::mutex> lock(proc_mutex_);
        pid = child_pid_;
        fd_in = stdin_fd_;
        fd_out = stdout_fd_;
        child_pid_ = -1;
        stdin_fd_ = -1;
        stdout_fd_ = -1;
    }
    if (fd_in >= 0) close(fd_in);
    if (pid > 0) {
        kill(pid, SIGTERM);
        int status = 0;
        waitpid(pid, &status, 0);
    }
    if (fd_out >= 0) close(fd_out);
#endif
    if (read_thread_.joinable()) {
        read_thread_.join();
    }
}

}  // namespace faceaccess
