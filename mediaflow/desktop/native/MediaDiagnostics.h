#pragma once

#include <QString>

// Installs the process-owned FFmpeg warning handler before any decoder starts.
QString configureMediaDiagnostics(const QString &runtimeRoot);
