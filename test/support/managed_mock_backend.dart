import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:http/http.dart' as http;

/// Manages an isolated local FastAPI Mock Backend subprocess for live-HTTP
/// Flutter integration tests so `flutter test` runs with 0 skips and
/// `live_network_attempts == 0`.
class ManagedMockBackend {
  ManagedMockBackend._({
    required this.baseUrl,
    required this.initialStats,
    required Process? process,
    StreamSubscription<String>? stdoutSub,
    StreamSubscription<String>? stderrSub,
  })  : _process = process,
        _stdoutSub = stdoutSub,
        _stderrSub = stderrSub;

  final String baseUrl;
  final Map<String, dynamic> initialStats;
  final Process? _process;
  final StreamSubscription<String>? _stdoutSub;
  final StreamSubscription<String>? _stderrSub;

  /// Ensures a mock backend is reachable at `http://127.0.0.1:<port><healthPath>`.
  ///
  /// If an external server is already listening on `<port>`, it is reused and
  /// left running on [dispose]. Otherwise [scriptRelativePath] (relative to
  /// repository root) is started using `backend/.venv` Python, waited on until
  /// HTTP 200, and terminated cleanly on [dispose].
  static Future<ManagedMockBackend> ensureStarted({
    required int port,
    required String healthPath,
    required String scriptRelativePath,
    Duration startupTimeout = const Duration(seconds: 25),
  }) async {
    final baseUrl = 'http://127.0.0.1:$port';
    final existing = await _probe(baseUrl, healthPath);
    if (existing != null) {
      return ManagedMockBackend._(
        baseUrl: baseUrl,
        initialStats: existing,
        process: null,
      );
    }

    final repoRoot = Directory.current.path;
    final scriptFile = File(
      '$repoRoot${Platform.pathSeparator}${scriptRelativePath.replaceAll('/', Platform.pathSeparator)}',
    );
    if (!scriptFile.existsSync()) {
      throw StateError(
        'Managed mock backend script not found: ${scriptFile.path}',
      );
    }

    final pythonExe = _resolvePythonExecutable(repoRoot);
    final process = await Process.start(
      pythonExe,
      <String>[scriptFile.path, '--port', '$port'],
      workingDirectory: '$repoRoot${Platform.pathSeparator}backend',
      runInShell: false,
    );

    final stderrBuffer = StringBuffer();
    final stdoutBuffer = StringBuffer();
    final stderrSub =
        process.stderr.transform(utf8.decoder).listen(stderrBuffer.write);
    final stdoutSub =
        process.stdout.transform(utf8.decoder).listen(stdoutBuffer.write);

    int? earlyExitCode;
    unawaited(
      process.exitCode.then((code) {
        earlyExitCode = code;
      }),
    );

    final deadline = DateTime.now().add(startupTimeout);
    while (DateTime.now().isBefore(deadline)) {
      if (earlyExitCode != null) {
        await stdoutSub.cancel();
        await stderrSub.cancel();
        throw StateError(
          'Managed mock backend exited early (code=$earlyExitCode) '
          'for ${scriptFile.path}.\nSTDOUT:\n$stdoutBuffer\nSTDERR:\n$stderrBuffer',
        );
      }
      final stats = await _probe(baseUrl, healthPath);
      if (stats != null) {
        return ManagedMockBackend._(
          baseUrl: baseUrl,
          initialStats: stats,
          process: process,
          stdoutSub: stdoutSub,
          stderrSub: stderrSub,
        );
      }
      await Future<void>.delayed(const Duration(milliseconds: 250));
    }

    process.kill(ProcessSignal.sigkill);
    await stdoutSub.cancel();
    await stderrSub.cancel();
    throw TimeoutException(
      'Timed out waiting for managed mock backend on $baseUrl$healthPath.\n'
      'STDOUT:\n$stdoutBuffer\nSTDERR:\n$stderrBuffer',
      startupTimeout,
    );
  }

  static String _resolvePythonExecutable(String repoRoot) {
    final sep = Platform.pathSeparator;
    final candidates = Platform.isWindows
        ? <String>[
            '$repoRoot${sep}backend$sep.venv${sep}Scripts${sep}python.exe',
            '$repoRoot${sep}backend${sep}venv${sep}Scripts${sep}python.exe',
          ]
        : <String>[
            '$repoRoot${sep}backend$sep.venv${sep}bin${sep}python',
            '$repoRoot${sep}backend${sep}venv${sep}bin${sep}python',
          ];
    for (final candidate in candidates) {
      if (File(candidate).existsSync()) {
        return candidate;
      }
    }
    return Platform.isWindows ? 'python' : 'python3';
  }

  static Future<Map<String, dynamic>?> _probe(
    String baseUrl,
    String healthPath,
  ) async {
    final client = http.Client();
    try {
      final resp = await client
          .get(Uri.parse('$baseUrl$healthPath'))
          .timeout(const Duration(seconds: 2));
      if (resp.statusCode == 200) {
        return jsonDecode(resp.body) as Map<String, dynamic>;
      }
    } catch (_) {
      // Server not ready yet.
    } finally {
      client.close();
    }
    return null;
  }

  /// Terminates the spawned process tree (no-op if reusing an external server).
  void dispose() {
    unawaited(_stdoutSub?.cancel());
    unawaited(_stderrSub?.cancel());
    final proc = _process;
    if (proc == null) return;
    if (Platform.isWindows) {
      // On Windows, `.venv\Scripts\python.exe` is a launcher shim that spawns
      // the real `python.exe` child process inheriting stdout/stderr pipes.
      // `taskkill /F /T /PID` terminates the entire tree cleanly.
      try {
        Process.runSync('taskkill', <String>['/F', '/T', '/PID', '${proc.pid}']);
      } catch (_) {
        proc.kill(ProcessSignal.sigkill);
      }
    } else {
      proc.kill(ProcessSignal.sigkill);
    }
  }
}
