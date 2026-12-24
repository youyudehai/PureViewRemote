// Wait for the app to exit before replacing its single-file executable.
// No destination, shell command, credentials or download URL are accepted.
#include <windows.h>
#include <bcrypt.h>
#include <winver.h>
#pragma comment(lib, "version.lib")
#include <filesystem>
#include <fstream>
#include <string>
#include <vector>
#include <cwctype>

namespace fs = std::filesystem;
using std::wstring;
constexpr auto stageVariable = L"PUREVIEW_UPDATE_STAGE";

struct Handle {
    HANDLE value;
    explicit Handle(HANDLE v) : value(v) {}
    ~Handle() { if (value && value != INVALID_HANDLE_VALUE) CloseHandle(value); }
    Handle(const Handle&) = delete;
    Handle& operator=(const Handle&) = delete;
};

bool stageName(const wstring& s) {
    return s.size() == 35 && s.compare(0, 11, L".pv-update-") == 0 &&
           s.find_first_not_of(L"0123456789abcdef", 11) == wstring::npos;
}

bool regular(const fs::path& path) {
    DWORD attributes = GetFileAttributesW(path.c_str());
    return attributes != INVALID_FILE_ATTRIBUTES &&
        !(attributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT));
}

wstring sha256(HANDLE file) {
    BCRYPT_ALG_HANDLE alg = nullptr;
    BCRYPT_HASH_HANDLE hash = nullptr;
    if (BCryptOpenAlgorithmProvider(&alg, BCRYPT_SHA256_ALGORITHM, nullptr, 0)) return {};
    std::vector<BYTE> buf(256 * 1024);
    BYTE sum[32]{};
    bool ok = !BCryptCreateHash(alg, &hash, nullptr, 0, nullptr, 0, 0);
    while (ok) {
        DWORD count = 0;
        ok = ReadFile(file, buf.data(), static_cast<DWORD>(buf.size()), &count, nullptr) != FALSE;
        if (!ok || !count) break;
        ok = !BCryptHashData(hash, buf.data(), count, 0);
    }
    if (ok) ok = !BCryptFinishHash(hash, sum, sizeof(sum), 0);
    if (hash) BCryptDestroyHash(hash);
    BCryptCloseAlgorithmProvider(alg, 0);
    if (!ok) return {};
    const wchar_t* hex = L"0123456789abcdef";
    wstring result;
    for (BYTE b : sum) { result += hex[b >> 4]; result += hex[b & 15]; }
    return result;
}

HANDLE reader(const fs::path& path) {
    return CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING,
                       FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_SEQUENTIAL_SCAN, nullptr);
}

HANDLE launch(const fs::path& path) {
    wstring cmd = L"\"" + path.wstring() + L"\"";
    STARTUPINFOW startup{};
    startup.cb = sizeof(startup);
    PROCESS_INFORMATION child{};
    if (!CreateProcessW(path.c_str(), cmd.data(), nullptr, nullptr, FALSE, 0, nullptr,
                        path.parent_path().c_str(), &startup, &child)) return nullptr;
    CloseHandle(child.hThread);
    return child.hProcess;
}

// PyInstaller's outer process may keep its image locked briefly after Python exits.
bool replace(const fs::path& target, const fs::path& file, const fs::path& backup) {
    for (int i = 0; i < 120; ++i) {
        if (ReplaceFileW(target.c_str(), file.c_str(), backup.empty() ? nullptr : backup.c_str(),
                         0, nullptr, nullptr)) return true;
        DWORD error = GetLastError();
        if (error != ERROR_SHARING_VIOLATION && error != ERROR_ACCESS_DENIED &&
            error != ERROR_LOCK_VIOLATION && error != ERROR_USER_MAPPED_FILE) break;
        Sleep(150);
    }
    return false;
}

enum class Outcome { ready, unchanged, restored, uncertain };

Outcome install(const fs::path& target, const fs::path& stage, const wstring& digest) {
    auto package = stage / L"package.bin", backup = stage / L"previous.exe", ready = stage / L"started";
    if (!regular(target) || !regular(package) || fs::exists(backup) || fs::exists(ready)
        || digest.size() != 64) return Outcome::unchanged;
    {
        Handle data(reader(package));
        if (data.value == INVALID_HANDLE_VALUE || sha256(data.value) != digest) return Outcome::unchanged;
    }
    if (!replace(target, package, backup)) {
        // ReplaceFile can leave the old image at the backup path on a partial failure.
        if (!fs::exists(target) && regular(backup) && MoveFileW(backup.c_str(), target.c_str()))
            return Outcome::restored;
        return fs::exists(backup) ? Outcome::uncertain : Outcome::unchanged;
    }
    {
        // Keep a read handle across process creation to prevent swapping the checked image.
        Handle check(reader(target));
        if (check.value != INVALID_HANDLE_VALUE && sha256(check.value) == digest &&
                SetEnvironmentVariableW(stageVariable, stage.filename().c_str())) {
            Handle child(launch(target));
            SetEnvironmentVariableW(stageVariable, nullptr);
            if (child.value) {
                for (int i = 0; i < 600; ++i) {
                    DWORD status = WaitForSingleObject(child.value, 100);
                    if (regular(ready)) {
                        DeleteFileW(backup.c_str());
                        return Outcome::ready;
                    }
                    if (status == WAIT_OBJECT_0) break;
                }
                // Never terminate an unresponsive or still-starting instance.
                if (WaitForSingleObject(child.value, 0) != WAIT_OBJECT_0) return Outcome::uncertain;
            }
        }
    }
    if (regular(backup) && replace(target, backup, {})) return Outcome::restored;
    return Outcome::uncertain;
}

// The waiting handle must refer to this product, even for a renamed portable copy.
bool isPureView(const fs::path& path) {
    DWORD n = GetFileVersionInfoSizeW(path.c_str(), nullptr);
    if (!n || n > 1024 * 1024) return false;
    std::vector<BYTE> blob(n);
    if (!GetFileVersionInfoW(path.c_str(), 0, n, blob.data())) return false;
    auto matches = [&](const wchar_t* key, const wchar_t* expected) {
        void* value = nullptr;
        UINT size = 0;
        return VerQueryValueW(blob.data(), key, &value, &size) && value && size > 0 &&
            wcscmp(static_cast<const wchar_t*>(value), expected) == 0;
    };
    return matches(L"\\StringFileInfo\\040904B0\\ProductName", L"PureView Remote") &&
           matches(L"\\StringFileInfo\\040904B0\\OriginalFilename", L"PureViewRemote.exe");
}

int apply(HANDLE parent, const wstring& digest, const fs::path& stage) {
    wchar_t path[32768]{};
    DWORD length = _countof(path);
    if (!QueryFullProcessImageNameW(parent, 0, path, &length)) return 2;
    fs::path target(path);
    if (!stageName(stage.filename().wstring()) || stage.parent_path() != target.parent_path() ||
        _wcsicmp(target.extension().c_str(), L".exe") ||
        (GetFileAttributesW(stage.c_str()) & FILE_ATTRIBUTE_REPARSE_POINT)) return 2;
    if (!isPureView(target)) return 2;
    if (WaitForSingleObject(parent, 60000) != WAIT_OBJECT_0) return 3;

    auto outcome = install(target, stage, digest);
    if (outcome == Outcome::ready) return 0;
    if (outcome == Outcome::restored || outcome == Outcome::unchanged) {
        // Only restart the unchanged or rolled-back application.
        if (regular(target)) {
            SetEnvironmentVariableW(stageVariable, stage.filename().c_str());
            Handle old(launch(target));
            SetEnvironmentVariableW(stageVariable, nullptr);
        }
        MessageBoxW(nullptr, L"更新未完成，已保留原版本。请确认没有其他实例占用程序，再重试。",
                    L"PureView Remote", MB_OK | MB_ICONWARNING);
    } else {
        wstring hint = L"暂未确认新版启动成功。请先检查程序状态。更新备份目录：\n" + stage.wstring();
        MessageBoxW(nullptr, hint.c_str(), L"PureView Remote", MB_OK | MB_ICONWARNING);
    }
    return 4;
}

// Build-time checks use disposable files. A successful update must actually
// restart the replacement. A rejected digest must leave the target untouched.
int selfTest(const fs::path& self) {
    wchar_t temp[MAX_PATH]{}, name[MAX_PATH]{};
    if (!GetTempPathW(MAX_PATH, temp) || !GetTempFileNameW(temp, L"pvu", 0, name)
            || !DeleteFileW(name) || !CreateDirectoryW(name, nullptr)) return 10;
    fs::path base(name), stage = base / L".pv-update-0123456789abcdef01234567";
    fs::path target = base / L"测试 PureView (1).exe", file = stage / L"package.bin";
    if (!fs::create_directory(stage) || !stageName(stage.filename().wstring())) return 11;
    std::ofstream(target) << "old";
    fs::copy_file(self, file);
    wstring digest;
    { Handle f(reader(file)); digest = sha256(f.value); }
    if (digest.size() != 64 || install(target, stage, wstring(64, L'0')) != Outcome::unchanged
            || fs::file_size(target) != 3) return 12;
    if (install(target, stage, digest) != Outcome::ready || fs::exists(stage / L"previous.exe")) return 13;
    fs::remove(stage / L"started");
    std::ofstream(file) << "broken";
    { Handle f(reader(file)); digest = sha256(f.value); }
    if (install(target, stage, digest) != Outcome::restored || fs::file_size(target) != fs::file_size(self))
        return 14;
    fs::remove(target);
    fs::remove(stage);
    fs::remove(base);
    return 0;
}

int wmain(int argc, wchar_t** argv) {
    try {
        SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX);
        wchar_t module[32768]{};
        if (!GetModuleFileNameW(nullptr, module, _countof(module))) return 1;
        fs::path self(module);
        if (argc == 2 && wstring(argv[1]) == L"--self-test") return selfTest(self);
        if (argc == 1) {
            wchar_t token[64]{};
            if (!GetEnvironmentVariableW(stageVariable, token, _countof(token)) || !stageName(token)) return 1;
            Handle marker(CreateFileW((self.parent_path() / token / L"started").c_str(), GENERIC_WRITE,
                0, nullptr, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, nullptr));
            return marker.value == INVALID_HANDLE_VALUE ? 1 : 0;
        }
        if (argc != 3) return 1;
        Handle parent(reinterpret_cast<HANDLE>(std::stoull(argv[1])));
        return apply(parent.value, argv[2], self.parent_path());
    } catch (...) {
        return 1;
    }
}
