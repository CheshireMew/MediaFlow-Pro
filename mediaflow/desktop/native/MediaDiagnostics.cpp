#include "MediaDiagnostics.h"

#include <QByteArray>
#include <QDir>
#include <QFileInfo>
#include <QLibrary>
#include <QMutex>
#include <QMutexLocker>
#include <QRegularExpression>
#include <QSet>

#include <cstdarg>
#include <cstdio>
#include <memory>

namespace {
using LogCallback = void (*)(void *, int, const char *, va_list);
using SetLogCallback = void (*)(LogCallback);
using GetLogLevel = int (*)();
using FormatLogLine = int (*)(void *, int, const char *, va_list, char *, int, int *);
constexpr int WarningLevel = 24;

struct DiagnosticState final
{
    QMutex initializationMutex;
    QMutex outputMutex;
    std::unique_ptr<QLibrary> library;
    GetLogLevel getLevel = nullptr;
    FormatLogLine formatLine = nullptr;
    QSet<QString> reported;
};

DiagnosticState &diagnostics()
{
    // FFmpeg can still log during process teardown; keep its callback state alive.
    static auto *state = new DiagnosticState;
    return *state;
}

void reportLine(const QByteArray &line, int level)
{
    if (line.trimmed().isEmpty())
        return;
    DiagnosticState &state = diagnostics();
    const QMutexLocker locker(&state.outputMutex);
    if (level <= WarningLevel) {
        // Decoder instances change on seek. Their addresses are not new errors.
        static const QRegularExpression addresses(QStringLiteral("(?<= @ )(?:0x)?[0-9a-fA-F]+"));
        QString key = QString::number(level) + QLatin1Char(':') + QString::fromUtf8(line).trimmed();
        key.replace(addresses, QStringLiteral("<decoder>"));
        if (state.reported.contains(key))
            return;
        state.reported.insert(key);
    }
    std::fwrite(line.constData(), 1, static_cast<size_t>(line.size()), stderr);
    if (!line.endsWith('\n'))
        std::fputc('\n', stderr);
    std::fflush(stderr);
}

struct PendingLine final
{
    void *context = nullptr;
    int level = 0;
    int printPrefix = 1;
    QByteArray text;
};

void receiveLog(void *context, int level, const char *format, va_list arguments)
{
    DiagnosticState &state = diagnostics();
    if (level > state.getLevel())
        return;
    thread_local PendingLine pending;
    if (context != pending.context || level != pending.level) {
        if (!pending.text.isEmpty()) {
            reportLine(pending.text, pending.level);
            pending.text.clear();
        }
        pending.context = context;
        pending.level = level;
        pending.printPrefix = 1;
    }
    QByteArray buffer(2048, '\0');
    const int initialPrefix = pending.printPrefix;
    va_list copy;
    va_copy(copy, arguments);
    const int required = state.formatLine(
        context, level, format, copy, buffer.data(), static_cast<int>(buffer.size()), &pending.printPrefix);
    va_end(copy);
    if (required < 0)
        return;
    if (required >= buffer.size()) {
        buffer.resize(required + 1);
        pending.printPrefix = initialPrefix;
        va_copy(copy, arguments);
        state.formatLine(
            context, level, format, copy, buffer.data(), static_cast<int>(buffer.size()), &pending.printPrefix);
        va_end(copy);
    }
    pending.text.append(buffer.constData());
    qsizetype newline;
    while ((newline = pending.text.indexOf('\n')) >= 0) {
        reportLine(pending.text.left(newline + 1), level);
        pending.text.remove(0, newline + 1);
    }
}
}

QString configureMediaDiagnostics(const QString &runtimeRoot)
{
    DiagnosticState &state = diagnostics();
    const QMutexLocker locker(&state.initializationMutex);
    if (state.library)
        return {};
    const QStringList patterns = {
        QStringLiteral("avutil-*.dll"), QStringLiteral("libavutil.so*"), QStringLiteral("libavutil*.dylib")};
    QSet<QString> candidates;
    for (const auto &entry : QDir(runtimeRoot).entryInfoList(patterns, QDir::Files))
        candidates.insert(entry.canonicalFilePath());
    if (candidates.size() != 1)
        return QStringLiteral("Expected one FFmpeg avutil library in %1").arg(runtimeRoot);
    auto library = std::make_unique<QLibrary>(*candidates.cbegin());
    library->setLoadHints(QLibrary::ResolveAllSymbolsHint | QLibrary::PreventUnloadHint);
    if (!library->load())
        return library->errorString();
    const auto setCallback = reinterpret_cast<SetLogCallback>(library->resolve("av_log_set_callback"));
    state.getLevel = reinterpret_cast<GetLogLevel>(library->resolve("av_log_get_level"));
    state.formatLine = reinterpret_cast<FormatLogLine>(library->resolve("av_log_format_line2"));
    if (!setCallback || !state.getLevel || !state.formatLine)
        return QStringLiteral("FFmpeg logging API is unavailable in %1").arg(library->fileName());
    state.library = std::move(library);
    setCallback(receiveLog);
    return {};
}
