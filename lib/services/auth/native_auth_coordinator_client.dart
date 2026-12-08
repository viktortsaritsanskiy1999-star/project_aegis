import 'dart:io';
import 'package:flutter/services.dart';

import 'auth_models.dart';

/// Immutable snapshot of the single authoritative Android native auth state.
class NativeAuthSessionSnapshot {
  final String patientId;
  final String deviceId;
  final String apiBaseUrl;
  final String accessToken;
  final String refreshToken;
  final DateTime expiresAt;
  final DateTime refreshExpiresAt;
  final String scope;
  final int stateVersion;
  final int sessionGeneration;
  final bool reauthRequired;
  final String? reauthReason;
  final bool inFlightRefreshPending;
  final DateTime? rateLimitedUntil;

  const NativeAuthSessionSnapshot({
    required this.patientId,
    required this.deviceId,
    required this.apiBaseUrl,
    required this.accessToken,
    required this.refreshToken,
    required this.expiresAt,
    required this.refreshExpiresAt,
    required this.scope,
    required this.stateVersion,
    required this.sessionGeneration,
    required this.reauthRequired,
    this.reauthReason,
    this.inFlightRefreshPending = false,
    this.rateLimitedUntil,
  });

  bool get isRefreshIndeterminate =>
      reauthRequired &&
      (reauthReason?.startsWith('refresh_indeterminate') == true ||
          reauthReason == 'refresh_token_already_dispatched' ||
          reauthReason == 'rotated_token_persist_failed');

  AuthSession toAuthSession() {
    final nowUtc = DateTime.now().toUtc();
    final expiresInSec = expiresAt.difference(nowUtc).inSeconds.clamp(0, 86400 * 30);
    return AuthSession(
      deviceId: deviceId,
      patientId: patientId,
      accessToken: accessToken,
      refreshToken: refreshToken,
      expiresIn: expiresInSec,
      expiresAt: expiresAt,
      refreshExpiresAt: refreshExpiresAt,
      scope: scope,
    );
  }

  static NativeAuthSessionSnapshot? fromMap(Map<dynamic, dynamic>? raw) {
    if (raw == null) return null;
    final patientId = raw['patientId']?.toString().trim() ?? '';
    final deviceId = raw['deviceId']?.toString().trim() ?? '';
    if (patientId.isEmpty || deviceId.isEmpty) return null;
    final expMs = (raw['expiresAtUtcMs'] as num?)?.toInt() ?? 0;
    final refExpMs = (raw['refreshExpiresAtUtcMs'] as num?)?.toInt() ?? 0;
    final rateMs = (raw['rateLimitedUntilUtcMs'] as num?)?.toInt() ?? 0;
    return NativeAuthSessionSnapshot(
      patientId: patientId,
      deviceId: deviceId,
      apiBaseUrl: raw['apiBaseUrl']?.toString().trim() ?? '',
      accessToken: raw['accessToken']?.toString().trim() ?? '',
      refreshToken: raw['refreshToken']?.toString().trim() ?? '',
      expiresAt: DateTime.fromMillisecondsSinceEpoch(expMs, isUtc: true),
      refreshExpiresAt: DateTime.fromMillisecondsSinceEpoch(refExpMs, isUtc: true),
      scope: raw['scope']?.toString().trim() ?? '',
      stateVersion: (raw['stateVersion'] as num?)?.toInt() ?? 1,
      sessionGeneration: (raw['sessionGeneration'] as num?)?.toInt() ?? 1,
      reauthRequired: raw['reauthRequired'] == true,
      reauthReason: raw['reauthReason']?.toString().trim(),
      inFlightRefreshPending: raw['inFlightRefreshPending'] == true,
      rateLimitedUntil: rateMs > 0
          ? DateTime.fromMillisecondsSinceEpoch(rateMs, isUtc: true)
          : null,
    );
  }
}

enum NativeRefreshOutcome {
  ready,
  transientUnavailable,
  sessionRevoked,
  reauthRequired,
  sessionChanged,
  channelUnavailable,
  unsupported,
}

class NativeRefreshResult {
  final NativeRefreshOutcome outcome;
  final NativeAuthSessionSnapshot? session;
  final bool wasRefreshed;
  final String? reason;
  final int? httpCode;
  final int? retryAfterSeconds;
  final bool indeterminate;

  const NativeRefreshResult({
    required this.outcome,
    this.session,
    this.wasRefreshed = false,
    this.reason,
    this.httpCode,
    this.retryAfterSeconds,
    this.indeterminate = false,
  });

  static NativeRefreshResult fromMap(Map<dynamic, dynamic>? raw) {
    if (raw == null) {
      return const NativeRefreshResult(outcome: NativeRefreshOutcome.unsupported);
    }
    final outcomeStr = raw['outcome']?.toString() ?? '';
    final outcome = switch (outcomeStr) {
      'ready' => NativeRefreshOutcome.ready,
      'transient_unavailable' => NativeRefreshOutcome.transientUnavailable,
      'session_revoked' => NativeRefreshOutcome.sessionRevoked,
      'reauth_required' => NativeRefreshOutcome.reauthRequired,
      'session_changed' => NativeRefreshOutcome.sessionChanged,
      _ => NativeRefreshOutcome.unsupported,
    };
    return NativeRefreshResult(
      outcome: outcome,
      session: NativeAuthSessionSnapshot.fromMap(
        raw['session'] as Map<dynamic, dynamic>?,
      ),
      wasRefreshed: raw['wasRefreshed'] == true,
      reason: raw['reason']?.toString(),
      httpCode: (raw['httpCode'] as num?)?.toInt(),
      retryAfterSeconds: (raw['retryAfterSeconds'] as num?)?.toInt(),
      indeterminate: raw['indeterminate'] == true,
    );
  }
}

/// Bridge contract to the single authoritative Android native refresh coordinator
/// (`com.hai.aegis/auth_coordinator`), enabling shared single-flight JWT rotation
/// between Flutter foreground and Android native background workers.
abstract class NativeAuthCoordinatorClient {
  /// True on platforms where the native coordinator is the SOLE authorized refresh owner
  /// (Android production and single-owner tests). When true, Flutter MUST NEVER fall back
  /// to an independent Dart `POST /api/v1/auth/refresh` on channel errors.
  bool get isAuthoritativeOwner => true;

  void setSessionUpdateHandler(void Function(NativeAuthSessionSnapshot snapshot)? handler);

  Future<NativeAuthSessionSnapshot?> readAuthoritativeSession();

  Future<NativeAuthSessionSnapshot?> syncSession({
    required AuthSession session,
    required String apiBaseUrl,
    int stateVersion = 0,
    bool isExplicitFreshLogin = false,
  });

  Future<NativeRefreshResult> refreshTokensSingleFlight({
    required String expectedPatientId,
    required String expectedDeviceId,
    bool forceRefresh = true,
    String? failedAccessToken,
  });

  Future<void> clearSession();
}

class MethodChannelNativeAuthCoordinatorClient implements NativeAuthCoordinatorClient {
  static const String channelName = 'com.hai.aegis/auth_coordinator';
  final MethodChannel _channel;
  final bool? _enforceSingleOwnerOverride;
  void Function(NativeAuthSessionSnapshot snapshot)? _updateHandler;

  MethodChannelNativeAuthCoordinatorClient({
    MethodChannel? channel,
    bool? enforceSingleOwner,
  })  : _channel = channel ?? const MethodChannel(channelName),
        _enforceSingleOwnerOverride = enforceSingleOwner {
    _channel.setMethodCallHandler(_handleNativeCall);
  }

  @override
  bool get isAuthoritativeOwner {
    if (_enforceSingleOwnerOverride != null) return _enforceSingleOwnerOverride;
    try {
      return Platform.isAndroid && !Platform.environment.containsKey('FLUTTER_TEST');
    } catch (_) {
      return false;
    }
  }

  Future<dynamic> _handleNativeCall(MethodCall call) async {
    if (call.method == 'onNativeAuthSessionUpdated') {
      final raw = call.arguments as Map<dynamic, dynamic>?;
      final snapshot = NativeAuthSessionSnapshot.fromMap(raw);
      if (snapshot != null) {
        _updateHandler?.call(snapshot);
      }
    }
    return null;
  }

  @override
  void setSessionUpdateHandler(void Function(NativeAuthSessionSnapshot snapshot)? handler) {
    _updateHandler = handler;
  }

  @override
  Future<NativeAuthSessionSnapshot?> readAuthoritativeSession() async {
    try {
      final res = await _channel.invokeMethod<Map<dynamic, dynamic>>('readAuthoritativeSession');
      return NativeAuthSessionSnapshot.fromMap(res);
    } on MissingPluginException {
      return null;
    } on PlatformException {
      return null;
    }
  }

  @override
  Future<NativeAuthSessionSnapshot?> syncSession({
    required AuthSession session,
    required String apiBaseUrl,
    int stateVersion = 0,
    bool isExplicitFreshLogin = false,
  }) async {
    try {
      final res = await _channel.invokeMethod<Map<dynamic, dynamic>>(
        'syncSession',
        <String, dynamic>{
          'patientId': session.patientId,
          'deviceId': session.deviceId,
          'apiBaseUrl': apiBaseUrl,
          'accessToken': session.accessToken,
          'refreshToken': session.refreshToken,
          'expiresAtUtcMs': session.expiresAt.toUtc().millisecondsSinceEpoch,
          'refreshExpiresAtUtcMs': session.refreshExpiresAt.toUtc().millisecondsSinceEpoch,
          'scope': session.scope,
          'stateVersion': stateVersion,
          'isExplicitFreshLogin': isExplicitFreshLogin,
        },
      );
      return NativeAuthSessionSnapshot.fromMap(res);
    } on MissingPluginException {
      return null;
    } on PlatformException {
      return null;
    }
  }

  @override
  Future<NativeRefreshResult> refreshTokensSingleFlight({
    required String expectedPatientId,
    required String expectedDeviceId,
    bool forceRefresh = true,
    String? failedAccessToken,
  }) async {
    try {
      final res = await _channel.invokeMethod<Map<dynamic, dynamic>>(
        'refreshTokensSingleFlight',
        <String, dynamic>{
          'expectedPatientId': expectedPatientId,
          'expectedDeviceId': expectedDeviceId,
          'forceRefresh': forceRefresh,
          if (failedAccessToken != null && failedAccessToken.isNotEmpty)
            'failedAccessToken': failedAccessToken,
        },
      );
      final parsed = NativeRefreshResult.fromMap(res);
      if (parsed.outcome == NativeRefreshOutcome.unsupported && isAuthoritativeOwner) {
        return const NativeRefreshResult(
          outcome: NativeRefreshOutcome.channelUnavailable,
          reason: 'native_channel_null_or_unknown_outcome',
        );
      }
      return parsed;
    } on MissingPluginException {
      return NativeRefreshResult(
        outcome: isAuthoritativeOwner
            ? NativeRefreshOutcome.channelUnavailable
            : NativeRefreshOutcome.unsupported,
        reason: 'missing_plugin_exception',
      );
    } on PlatformException catch (e) {
      return NativeRefreshResult(
        outcome: isAuthoritativeOwner
            ? NativeRefreshOutcome.channelUnavailable
            : NativeRefreshOutcome.unsupported,
        reason: 'platform_exception_${e.code}',
      );
    }
  }

  @override
  Future<void> clearSession() async {
    try {
      await _channel.invokeMethod<bool>('clearSession');
    } on MissingPluginException {
      // Non-Android / unit test environment
    } on PlatformException {
      // Best-effort clear
    }
  }
}
