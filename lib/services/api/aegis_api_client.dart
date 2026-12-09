import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;
import '../auth/auth_models.dart';
import 'medical_ai_api_models.dart';
import 'wellness_api_models.dart';
import 'vitals_api_models.dart';

typedef TokenProvider = Future<String?> Function();

class AegisApiClient {
  /// Compile-time backend URL override (`--dart-define=AEGIS_API_BASE_URL=...`).
  /// Enables physical-device / local development builds without altering defaults.
  static const String environmentBaseUrl = String.fromEnvironment(
    'AEGIS_API_BASE_URL',
  );

  static const Duration defaultCrudTimeout = Duration(seconds: 15);
  static const Duration defaultM1Timeout = Duration(seconds: 90);
  static const Duration defaultChatTimeout = Duration(seconds: 90);
  static const Duration defaultEcgTimeout = Duration(seconds: 120);
  static const Duration defaultOcrTimeout = Duration(seconds: 180);
  static const Duration defaultConsiliumTimeout = Duration(seconds: 180);

  final String baseUrl;
  TokenProvider? _tokenProvider;
  Object? _attachedSessionManager;
  void Function(Object? manager)? _onSessionManagerChanged;
  final Duration? _globalTimeoutOverride;
  final Duration? _crudTimeoutOverride;
  final Duration? _m1TimeoutOverride;
  final Duration? _chatTimeoutOverride;
  final Duration? _ecgTimeoutOverride;
  final Duration? _ocrTimeoutOverride;
  final Duration? _consiliumTimeoutOverride;
  final http.Client _client;

  AegisApiClient({
    String? baseUrl,
    TokenProvider? tokenProvider,
    Duration? timeout,
    Duration? crudTimeout,
    Duration? m1Timeout,
    Duration? chatTimeout,
    Duration? ecgTimeout,
    Duration? ocrTimeout,
    Duration? consiliumTimeout,
    http.Client? client,
  })  : baseUrl = (baseUrl ?? _defaultBaseUrl()).replaceAll(RegExp(r'/+$'), ''),
        _tokenProvider = tokenProvider,
        _globalTimeoutOverride = timeout,
        _crudTimeoutOverride = crudTimeout,
        _m1TimeoutOverride = m1Timeout,
        _chatTimeoutOverride = chatTimeout,
        _ecgTimeoutOverride = ecgTimeout,
        _ocrTimeoutOverride = ocrTimeout,
        _consiliumTimeoutOverride = consiliumTimeout,
        _client = client ?? http.Client();

  /// Resolved timeout for standard CRUD / polling / auth / vitals endpoints (`15s` default).
  Duration get crudTimeout =>
      _crudTimeoutOverride ?? _globalTimeoutOverride ?? defaultCrudTimeout;

  /// Resolved timeout for M1 Blind Anamnesis intake (`90s` default).
  Duration get m1Timeout =>
      _m1TimeoutOverride ?? _globalTimeoutOverride ?? defaultM1Timeout;

  /// Resolved timeout for interactive Athena chat turns (`90s` default).
  Duration get chatTimeout =>
      _chatTimeoutOverride ?? _globalTimeoutOverride ?? defaultChatTimeout;

  /// Resolved timeout for ECG Vision analysis (`120s` default).
  Duration get ecgTimeout =>
      _ecgTimeoutOverride ?? _globalTimeoutOverride ?? defaultEcgTimeout;

  /// Resolved timeout for multi-page Lab Vision OCR intake (`180s` default).
  Duration get ocrTimeout =>
      _ocrTimeoutOverride ?? _globalTimeoutOverride ?? defaultOcrTimeout;

  /// Resolved timeout for multi-model Primary / Weekly Consilium pipelines (`180s` default).
  Duration get consiliumTimeout =>
      _consiliumTimeoutOverride ?? _globalTimeoutOverride ?? defaultConsiliumTimeout;

  /// Backward-compatible general timeout getter (reflects [crudTimeout]).
  Duration get timeout => crudTimeout;

  static String _formatTimeoutLabel(Duration duration) {
    if (duration.inSeconds >= 1) {
      return '${duration.inSeconds}s';
    }
    return '${duration.inMilliseconds}ms';
  }

  TokenProvider? get tokenProvider => _tokenProvider;

  /// Returns the currently attached [AuthSessionManager] instance, if any.
  Object? get attachedSessionManager => _attachedSessionManager;

  /// Binds or updates the [TokenProvider] delegate (e.g., `authSessionManager.getValidAccessToken`).
  void bindTokenProvider(TokenProvider? provider) {
    _tokenProvider = provider;
  }

  /// Attaches an [AuthSessionManager] to this client for automatic discovery by dependent queues.
  void attachSessionManager(Object? manager) {
    _attachedSessionManager = manager;
    _onSessionManagerChanged?.call(manager);
  }

  /// Registers a listener notified when an [AuthSessionManager] is attached or detached.
  void setSessionManagerListener(void Function(Object? manager)? listener) {
    _onSessionManagerChanged = listener;
  }

  /// Resolves the backend base URL with explicit dev/production separation.
  /// Release builds enforce fail-closed HTTPS: missing or non-HTTPS URLs throw
  /// [AegisConfigurationException] and never fall back to cleartext HTTP.
  @visibleForTesting
  static String resolveDefaultBaseUrl({
    String configuredOverride = environmentBaseUrl,
    bool isRelease = kReleaseMode,
    bool? isAndroidOverride,
  }) {
    final String trimmed = configuredOverride.trim();
    if (isRelease) {
      final Uri? parsed = Uri.tryParse(trimmed);
      final bool isValidHttps = trimmed.isNotEmpty &&
          parsed != null &&
          parsed.scheme.toLowerCase() == 'https' &&
          parsed.hasAuthority &&
          parsed.host.isNotEmpty;
      if (!isValidHttps) {
        throw const AegisConfigurationException(
          'Release build requires a valid HTTPS backend URL via '
          '--dart-define=AEGIS_API_BASE_URL=https://<host>. '
          'Cleartext http:// fallback is forbidden in release builds.',
        );
      }
      return trimmed;
    }
    if (trimmed.isNotEmpty) {
      return trimmed;
    }
    final bool isAndroid = isAndroidOverride ?? (!kIsWeb && Platform.isAndroid);
    // Android emulator loopback alias is 10.0.2.2; desktop / iOS / tests / adb reverse use 127.0.0.1
    if (isAndroid) {
      return 'http://10.0.2.2:8080';
    }
    return 'http://127.0.0.1:8080';
  }

  static String _defaultBaseUrl() => resolveDefaultBaseUrl();

  Map<String, String> _buildJsonHeaders() {
    return <String, String>{
      'Content-Type': 'application/json',
      'Accept': 'application/json',
    };
  }

  Future<Map<String, String>> _buildHeaders({String? accessToken}) async {
    final headers = _buildJsonHeaders();
    if (accessToken != null && accessToken.trim().isNotEmpty) {
      headers['Authorization'] = 'Bearer ${accessToken.trim()}';
    } else if (_tokenProvider != null) {
      final token = await _tokenProvider!();
      if (token != null && token.trim().isNotEmpty) {
        headers['Authorization'] = 'Bearer ${token.trim()}';
      }
    }
    return headers;
  }

  /// Returns whether a valid authorization token is currently provided.
  /// If a tokenProvider is configured, verifies it resolves to a non-empty token string.
  /// If tokenProvider is omitted (null), defaults to true for test mock compatibility.
  Future<bool> hasAuthToken() async {
    if (_tokenProvider == null) return true;
    try {
      final token = await _tokenProvider!();
      return token != null && token.trim().isNotEmpty;
    } catch (_) {
      return false;
    }
  }

  /// Resolves the current authorization token string, or null if unauthenticated.
  Future<String?> getAuthToken() async {
    if (_tokenProvider == null) return null;
    try {
      final token = await _tokenProvider!();
      return (token != null && token.trim().isNotEmpty) ? token.trim() : null;
    } catch (_) {
      return null;
    }
  }

  /// Redacts sensitive tokens, JWTs, refresh tokens, and pairing codes from log strings.
  static String sanitizeLogMessage(String message) {
    var sanitized = message.replaceAll(
      RegExp(r'Bearer\s+[^\s",}\])]+', caseSensitive: false),
      'Bearer [REDACTED]',
    );
    sanitized = sanitized.replaceAll(
      RegExp(r'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+'),
      '[REDACTED_JWT]',
    );
    sanitized = sanitized.replaceAll(
      RegExp(r'aegis_rt_[^\s",}\])]+'),
      '[REDACTED_RT]',
    );
    sanitized = sanitized.replaceAllMapped(
      RegExp(
        r'(["\x27]?(?:access_token|refresh_token|pairing_code|accessToken|refreshToken|pairingCode|id_token|idToken)["\x27]?\s*[:=]\s*["\x27]?)([^"\x27,\s}\])]+)(["\x27]?)',
        caseSensitive: false,
      ),
      (m) => '${m.group(1)}[REDACTED]${m.group(3)}',
    );
    return sanitized;
  }

  void _log(String message) {
    final sanitized = sanitizeLogMessage(message);
    debugPrint('[AegisApiClient] $sanitized');
  }

  String? _extractHeaderValue(Map<String, String> headers, String targetName) {
    final needle = targetName.toLowerCase();
    for (final entry in headers.entries) {
      if (entry.key.toLowerCase() == needle) {
        final trimmed = entry.value.trim();
        return trimmed.isNotEmpty ? trimmed : null;
      }
    }
    return null;
  }

  Duration? _extractRetryAfter(Map<String, String> headers) {
    final rawValue = _extractHeaderValue(headers, 'retry-after');
    if (rawValue == null || rawValue.isEmpty) return null;
    final seconds = int.tryParse(rawValue);
    if (seconds != null && seconds >= 0) {
      return Duration(seconds: seconds);
    }
    return null;
  }

  AegisConflictException _buildConflictException(
    http.Response response,
    String safeDetail,
    String safeBody,
  ) {
    String? errorCode = _extractHeaderValue(response.headers, 'x-aegis-error-code');
    String? cycleId;
    bool? samePayload;
    String? payloadHash;
    String? inFlightPayloadHash;
    String? expectedPayloadHash;
    String? actualPayloadHash;
    bool? sameImage;
    bool? sameDocument;
    bool? sameIdempotencyKey;
    String? imageHash;
    String? inFlightImageHash;
    String? documentFingerprint;
    String? inFlightDocumentFingerprint;
    String? operationId;
    String? inFlightOperationId;
    String? operationSignature;
    String? inFlightOperationSignature;
    String? idempotencyKey;
    String? inFlightIdempotencyKey;
    String? expiresAtUtc;
    String? chatId;
    bool? weeklyRolloverPending;
    String? weeklyRolloverStatus;
    int? rolloverFromWeek;
    int? rolloverToWeek;
    Duration? retryAfter = _extractRetryAfter(response.headers);
    String message = safeDetail;

    try {
      final decoded = json.decode(response.body);
      if (decoded is Map) {
        final rawDetail = decoded['detail'];
        final Map? structured = rawDetail is Map
            ? rawDetail
            : (decoded.containsKey('code') || decoded.containsKey('reason')
                ? decoded
                : null);

        if (structured != null) {
          final parsedCode =
              (structured['code'] ?? structured['reason'] ?? structured['error'])
                  ?.toString()
                  .trim();
          if (parsedCode != null && parsedCode.isNotEmpty) {
            errorCode = parsedCode;
          }
          final rawMsg =
              (structured['message'] ?? structured['error'])?.toString().trim();
          if (rawMsg != null && rawMsg.isNotEmpty) {
            message = sanitizeLogMessage(rawMsg);
          }
          cycleId = structured['cycle_id']?.toString().trim();
          chatId = structured['chat_id']?.toString().trim();
          if (structured['weekly_rollover_pending'] is bool) {
            weeklyRolloverPending = structured['weekly_rollover_pending'] as bool;
          }
          weeklyRolloverStatus =
              structured['weekly_rollover_status']?.toString().trim();
          if (structured['rollover_from_week'] is num) {
            rolloverFromWeek = (structured['rollover_from_week'] as num).toInt();
          }
          if (structured['rollover_to_week'] is num) {
            rolloverToWeek = (structured['rollover_to_week'] as num).toInt();
          }
          if (structured['same_payload'] is bool) {
            samePayload = structured['same_payload'] as bool;
          }
          if (structured['same_image'] is bool) {
            sameImage = structured['same_image'] as bool;
          }
          if (structured['same_document'] is bool) {
            sameDocument = structured['same_document'] as bool;
          }
          if (structured['same_idempotency_key'] is bool) {
            sameIdempotencyKey = structured['same_idempotency_key'] as bool;
          } else if (structured['same_key'] is bool) {
            sameIdempotencyKey = structured['same_key'] as bool;
          }
          payloadHash = structured['payload_hash']?.toString().trim();
          inFlightPayloadHash =
              structured['in_flight_payload_hash']?.toString().trim();
          expectedPayloadHash =
              structured['expected_payload_hash']?.toString().trim();
          actualPayloadHash =
              (structured['actual_payload_hash'] ?? structured['payload_hash'])
                  ?.toString()
                  .trim();
          imageHash = structured['image_hash']?.toString().trim();
          inFlightImageHash =
              structured['in_flight_image_hash']?.toString().trim();
          documentFingerprint =
              structured['document_fingerprint']?.toString().trim();
          inFlightDocumentFingerprint =
              structured['in_flight_document_fingerprint']?.toString().trim();
          operationId = structured['operation_id']?.toString().trim();
          inFlightOperationId =
              structured['in_flight_operation_id']?.toString().trim();
          operationSignature =
              structured['operation_signature']?.toString().trim();
          inFlightOperationSignature =
              structured['in_flight_operation_signature']?.toString().trim();
          idempotencyKey = structured['idempotency_key']?.toString().trim();
          inFlightIdempotencyKey =
              structured['in_flight_idempotency_key']?.toString().trim();
          expiresAtUtc = structured['expires_at_utc']?.toString().trim();
          if (retryAfter == null && structured['retry_after_seconds'] is num) {
            final secs = (structured['retry_after_seconds'] as num).toInt();
            if (secs >= 0) {
              retryAfter = Duration(seconds: secs);
            }
          }
        }
      }
    } catch (_) {}

    if (errorCode == null || errorCode.isEmpty) {
      final lower = message.toLowerCase();
      if (lower.contains('already_finalized') ||
          lower.contains('already finalized') ||
          lower.contains('already been executed') ||
          lower.contains('already been prepared') ||
          lower.contains('already completed')) {
        errorCode = 'already_finalized';
      } else if (lower.contains('version_conflict') ||
          lower.contains('version conflict') ||
          lower.contains('lease') ||
          lower.contains('superseded')) {
        errorCode = 'version_conflict';
      } else if (lower.contains('m1_in_flight')) {
        errorCode = 'm1_in_flight';
      } else if (lower.contains('ecg_in_flight')) {
        errorCode = 'ecg_in_flight';
      } else if (lower.contains('lab_ocr_in_flight')) {
        errorCode = 'lab_ocr_in_flight';
      } else if (lower.contains('mode2_in_flight')) {
        errorCode = 'mode2_in_flight';
      } else if (lower.contains('mode2_idempotency_conflict')) {
        errorCode = 'mode2_idempotency_conflict';
      } else if (lower.contains('mode2_lease_lost')) {
        errorCode = 'mode2_lease_lost';
      } else if (lower.contains('athena_chat_in_flight')) {
        errorCode = 'athena_chat_in_flight';
      } else if (lower.contains('athena_chat_idempotency_conflict')) {
        errorCode = 'athena_chat_idempotency_conflict';
      } else if (lower.contains('athena_chat_lease_lost')) {
        errorCode = 'athena_chat_lease_lost';
      } else if (lower.contains('athena_chat_archived_read_only') ||
          lower.contains('archived (read-only)')) {
        errorCode = 'athena_chat_archived_read_only';
      } else if (lower.contains('athena_weekly_rollover_pending') ||
          lower.contains('weekly transition from week')) {
        errorCode = 'athena_weekly_rollover_pending';
      } else if (lower.contains('idempotency_key_payload_mismatch')) {
        errorCode = 'idempotency_key_payload_mismatch';
      } else if (lower.contains('invalid_idempotency_key')) {
        errorCode = 'invalid_idempotency_key';
      }
    }

    return AegisConflictException(
      message,
      statusCode: 409,
      responseBody: safeBody,
      errorCode: errorCode,
      cycleId: cycleId,
      samePayload: samePayload,
      payloadHash: payloadHash,
      inFlightPayloadHash: inFlightPayloadHash,
      expectedPayloadHash: expectedPayloadHash,
      actualPayloadHash: actualPayloadHash,
      sameImage: sameImage,
      sameDocument: sameDocument,
      sameIdempotencyKey: sameIdempotencyKey,
      imageHash: imageHash,
      inFlightImageHash: inFlightImageHash,
      documentFingerprint: documentFingerprint,
      inFlightDocumentFingerprint: inFlightDocumentFingerprint,
      operationId: operationId,
      inFlightOperationId: inFlightOperationId,
      operationSignature: operationSignature,
      inFlightOperationSignature: inFlightOperationSignature,
      idempotencyKey: idempotencyKey,
      inFlightIdempotencyKey: inFlightIdempotencyKey,
      retryAfter: retryAfter,
      expiresAtUtc: expiresAtUtc,
      chatId: chatId,
      weeklyRolloverPending: weeklyRolloverPending,
      weeklyRolloverStatus: weeklyRolloverStatus,
      rolloverFromWeek: rolloverFromWeek,
      rolloverToWeek: rolloverToWeek,
    );
  }

  String? _extractStructuredErrorCode(http.Response response) {
    final headerCode = _extractHeaderValue(response.headers, 'x-aegis-error-code');
    if (headerCode != null && headerCode.trim().isNotEmpty) {
      return headerCode.trim();
    }
    try {
      final decoded = json.decode(response.body);
      if (decoded is Map) {
        final rawDetail = decoded['detail'];
        if (rawDetail is Map) {
          final code = (rawDetail['code'] ?? rawDetail['reason'])?.toString().trim();
          if (code != null && code.isNotEmpty) return code;
        }
        final topCode = decoded['code']?.toString().trim();
        if (topCode != null && topCode.isNotEmpty) return topCode;
      }
    } catch (_) {}
    return null;
  }

  Never _handleErrorResponse(http.Response response) {
    String detail = 'HTTP error ${response.statusCode}';
    try {
      final decoded = json.decode(response.body);
      if (decoded is Map && decoded.containsKey('detail')) {
        final rawDetail = decoded['detail'];
        if (rawDetail is Map && rawDetail['message'] != null) {
          detail = rawDetail['message'].toString();
        } else {
          detail = rawDetail.toString();
        }
      }
    } catch (_) {
      detail = response.body.isNotEmpty ? response.body : detail;
    }

    final safeDetail = sanitizeLogMessage(detail);
    final safeBody = sanitizeLogMessage(response.body);
    _log('Error ${response.statusCode}: $safeDetail');

    switch (response.statusCode) {
      case 400:
        throw AegisBadRequestException(
          safeDetail,
          statusCode: 400,
          responseBody: safeBody,
          errorCode: _extractStructuredErrorCode(response),
        );
      case 401:
        throw AegisAuthException(safeDetail, statusCode: 401, responseBody: safeBody);
      case 403:
        if (safeDetail.toLowerCase().contains('scope')) {
          final scopeMatch = RegExp(
            r'(?:Missing required scope|insufficient scope)[:\s]+([a-zA-Z0-9_:-]+)',
            caseSensitive: false,
          ).firstMatch(safeDetail);
          throw AegisInsufficientScopeException(
            safeDetail,
            statusCode: 403,
            responseBody: safeBody,
            requiredScope: scopeMatch?.group(1),
          );
        }
        throw AegisForbiddenException(safeDetail, statusCode: 403, responseBody: safeBody);
      case 404:
        throw AegisCycleNotFoundException(safeDetail, statusCode: 404, responseBody: safeBody);
      case 409:
        throw _buildConflictException(response, safeDetail, safeBody);
      case 422:
        throw AegisValidationException(
          safeDetail,
          statusCode: 422,
          responseBody: safeBody,
          errorCode: _extractStructuredErrorCode(response),
        );
      case 429:
        throw AegisRateLimitException(
          safeDetail,
          statusCode: 429,
          responseBody: safeBody,
          retryAfter: _extractRetryAfter(response.headers),
        );
      case 503:
        throw AegisServiceUnavailableException(safeDetail, statusCode: 503, responseBody: safeBody);
      default:
        if (response.statusCode >= 500) {
          throw AegisServerException(
            safeDetail,
            statusCode: response.statusCode,
            responseBody: safeBody,
          );
        }
        throw AegisNetworkException(
          safeDetail,
          statusCode: response.statusCode,
          responseBody: safeBody,
        );
    }
  }

  /// Sends an authenticated request with automatic single token refresh retry on HTTP 401.
  /// Strictly retries at most once. Never retries if an explicit access token was provided.
  Future<http.Response> _sendWithAuthRetry({
    required Future<http.Response> Function(String? token) sendRequest,
    String? explicitAccessToken,
  }) async {
    String? token = explicitAccessToken;
    if (token == null && _tokenProvider != null) {
      token = await _tokenProvider!();
    }

    var response = await sendRequest(token);

    if (response.statusCode == 401 && explicitAccessToken == null) {
      _log('Received 401 Unauthorized. Attempting single token refresh...');
      String? refreshedToken;
      try {
        if (_attachedSessionManager != null) {
          final dynamic mgr = _attachedSessionManager;
          refreshedToken = await mgr.refreshSession();
        } else if (_tokenProvider != null) {
          refreshedToken = await _tokenProvider!();
        }
      } catch (e) {
        _log('Token refresh attempt failed: $e');
      }

      if (refreshedToken != null && refreshedToken.isNotEmpty) {
        _log('Retrying request with refreshed access token...');
        response = await sendRequest(refreshedToken);
      }
    }

    return response;
  }

  /// Atomically pair a mobile device using a single-use 6-digit pairing code (`POST /api/v1/auth/pair`).
  /// Does not use `tokenProvider` and never logs `pairingCode` or returned tokens.
  Future<DevicePairResponse> pairDevice(DevicePairRequest request) async {
    final uri = Uri.parse('$baseUrl/api/v1/auth/pair');
    final payloadJson = json.encode(request.toJson());
    final requestTimeout = crudTimeout;
    try {
      final headers = _buildJsonHeaders();
      _log('POST $uri (deviceName: ${request.deviceName}, platform: ${request.platform})');
      final response = await _client.post(uri, headers: headers, body: payloadJson).timeout(requestTimeout);

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return DevicePairResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (_) {
      _log('Timeout on $uri');
      throw AegisTimeoutException('Device pairing timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: ${e.message}');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: ${e.message}');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Authenticate device with Google ID Token (`POST /api/v1/auth/google`).
  /// Does not use `tokenProvider` and never logs `idToken` or returned tokens.
  Future<DevicePairResponse> authenticateWithGoogle(GoogleAuthRequest request) async {
    final uri = Uri.parse('$baseUrl/api/v1/auth/google');
    final payloadJson = json.encode(request.toJson());
    final requestTimeout = crudTimeout;
    try {
      final headers = _buildJsonHeaders();
      _log('POST $uri (deviceName: ${request.deviceName}, platform: ${request.platform})');
      final response = await _client.post(uri, headers: headers, body: payloadJson).timeout(requestTimeout);

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return DevicePairResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (_) {
      _log('Timeout on $uri');
      throw AegisTimeoutException('Google authentication timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: ${e.message}');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: ${e.message}');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Atomically rotate a single-use refresh token and obtain a new JWT access token (`POST /api/v1/auth/refresh`).
  /// Strictly executes at most once per call without automatic retries to prevent Token Reuse Detection.
  Future<TokenRefreshResponse> refreshTokens(TokenRefreshRequest request) async {
    final uri = Uri.parse('$baseUrl/api/v1/auth/refresh');
    final payloadJson = json.encode(request.toJson());
    final requestTimeout = crudTimeout;
    try {
      final headers = _buildJsonHeaders();
      _log('POST $uri (deviceId: ${request.deviceId})');
      final response = await _client.post(uri, headers: headers, body: payloadJson).timeout(requestTimeout);

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return TokenRefreshResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (_) {
      _log('Timeout on $uri');
      throw AegisTimeoutException('Token refresh timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: ${e.message}');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: ${e.message}');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Revoke the authenticated device's own session (`POST /api/v1/auth/revoke`).
  /// Accepts an explicit [accessToken] and/or a [DeviceRevokeRequest] payload with `(device_id, refresh_token)`.
  Future<DeviceRevokeResponse> revokeDevice(
    DeviceRevokeRequest request, {
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/auth/revoke');
    final bodyMap = request.toJson();
    final payloadJson = bodyMap.isNotEmpty ? json.encode(bodyMap) : null;
    final requestTimeout = crudTimeout;
    try {
      final headers = _buildJsonHeaders();
      if (accessToken != null && accessToken.trim().isNotEmpty) {
        headers['Authorization'] = 'Bearer ${accessToken.trim()}';
      } else if (tokenProvider != null &&
          (request.refreshToken == null || request.refreshToken!.trim().isEmpty)) {
        final providedToken = await tokenProvider!();
        if (providedToken != null && providedToken.trim().isNotEmpty) {
          headers['Authorization'] = 'Bearer ${providedToken.trim()}';
        }
      }

      _log('POST $uri (deviceId: ${request.deviceId ?? "current"})');
      final response = await _client
          .post(uri, headers: headers, body: payloadJson)
          .timeout(requestTimeout);

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return DeviceRevokeResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (_) {
      _log('Timeout on $uri');
      throw AegisTimeoutException('Device revocation timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: ${e.message}');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: ${e.message}');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Query current active medical cycle
  Future<MedicalCycleResponse> getCurrentCycle({String? accessToken}) async {
    final uri = Uri.parse('$baseUrl/api/v1/cycle/current');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return MedicalCycleResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// S3 Health Connect incremental sync reconciliation (`POST /api/v1/vitals/sync-reconcile`).
  /// Soft-deletes non-historical Health Connect records removed via DeletionChange or
  /// superseded via UpsertionChange strictly inside [cycleId].
  Future<Map<String, dynamic>> reconcileVitalsSync({
    required String cycleId,
    List<String> deletedRecordIds = const [],
    List<String> replacedRecordIds = const [],
    List<String> excludeIdempotencyKeys = const [],
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/vitals/sync-reconcile');
    final payloadJson = json.encode({
      'cycle_id': cycleId,
      'deleted_record_ids': deletedRecordIds,
      'replaced_record_ids': replacedRecordIds,
      if (excludeIdempotencyKeys.isNotEmpty)
        'exclude_idempotency_keys': excludeIdempotencyKeys,
    });
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log(
            'POST $uri (deleted=${deletedRecordIds.length}, replaced=${replacedRecordIds.length} for cycle $cycleId)',
          );
          return await _client
              .post(uri, headers: headers, body: payloadJson)
              .timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        return json.decode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>;
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Vitals sync reconciliation timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Atomically ingest a batch of measurements
  Future<HealthMeasurementBatchResponse> postVitalsBatch(
    HealthMeasurementCreateBatch batch, {
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/vitals/batch');
    final payloadJson = json.encode(batch.toJson());
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('POST $uri (${batch.measurements.length} items for cycle ${batch.cycleId})');
          return await _client.post(uri, headers: headers, body: payloadJson).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200 || response.statusCode == 201) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return HealthMeasurementBatchResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Batch ingestion timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// HR-01: Submit raw 24-hour watch HR history or explicit manual resting pulse
  /// so Backend computes and persists the single authoritative Clinical HR Baseline.
  Future<ClinicalBaselineResponseDto> submitClinicalBaseline(
    ClinicalBaselineCreateRequestDto request, {
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/vitals/clinical-baseline');
    final payloadJson = json.encode(request.toJson());
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log(
            'POST $uri (mode=${request.mode}, samples=${request.samples.length}, cycle=${request.cycleId})',
          );
          return await _client
              .post(uri, headers: headers, body: payloadJson)
              .timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200 || response.statusCode == 201) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return ClinicalBaselineResponseDto.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Clinical baseline request timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// HR-01: Fetch the stored authoritative Clinical HR Baseline for a medical cycle.
  Future<ClinicalBaselineResponseDto> getClinicalBaseline({
    required String cycleId,
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/vitals/clinical-baseline').replace(
      queryParameters: {'cycle_id': cycleId},
    );
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client
              .get(uri, headers: headers)
              .timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return ClinicalBaselineResponseDto.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Clinical baseline fetch timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Ingest single measurement
  Future<HealthMeasurementResponse> postSingleMeasurement(
    HealthMeasurementCreate measurement, {
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/vitals/measurement');
    final payloadJson = json.encode(measurement.toJson());
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('POST $uri (pulse: ${measurement.pulse}, source: ${measurement.source})');
          return await _client.post(uri, headers: headers, body: payloadJson).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200 || response.statusCode == 201) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return HealthMeasurementResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Measurement ingestion timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Submits an explicit patient Mode 2 activity response (`POST /api/v1/vitals/mode2/workout-response`).
  /// Supports both Yes (`is_workout: true`) and No (`is_workout: false`) even before `/vitals/batch` syncs.
  /// Preserves caller-supplied [idempotencyKey] across 401 auth retries and technical retries.
  Future<Mode2EpisodeSummaryResponse> postMode2WorkoutResponse(
    Mode2WorkoutResponseRequest request, {
    String? idempotencyKey,
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/vitals/mode2/workout-response');
    final effectiveKey = (idempotencyKey ?? request.idempotencyKey)?.trim();
    final bodyMap = request.toJson();
    if (effectiveKey != null && effectiveKey.isNotEmpty) {
      bodyMap['idempotency_key'] = effectiveKey;
    }
    final payloadJson = json.encode(bodyMap);
    final requestTimeout = chatTimeout;

    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          if (effectiveKey != null && effectiveKey.isNotEmpty) {
            headers['Idempotency-Key'] = effectiveKey;
          }
          _log(
            'POST $uri (isWorkout: ${request.isWorkout}, cycle: ${request.cycleId ?? "session"}, session: ${request.sessionId}, hasKey: ${effectiveKey != null && effectiveKey.isNotEmpty})',
          );
          return await _client
              .post(uri, headers: headers, body: payloadJson)
              .timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200 || response.statusCode == 201) {
        final data = Map<String, dynamic>.from(
          json.decode(response.body) as Map,
        );
        final replayHeader =
            _extractHeaderValue(response.headers, 'x-aegis-idempotent-replay');
        if (replayHeader?.toLowerCase() == 'true' &&
            data['idempotent_replay'] != true) {
          data['idempotent_replay'] = true;
        }
        return Mode2EpisodeSummaryResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Mode 2 workout response timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Queries the authoritative smartwatch monitoring directive (`GET /api/v1/vitals/monitoring/directive`)
  /// derived strictly from existing Mode 2 episode, WorkoutSession, and Pro thresholds (S4-C).
  Future<Map<String, dynamic>?> getWatchMonitoringDirective({
    String? cycleId,
    String? accessToken,
  }) async {
    final cleanCycle = cycleId?.trim();
    final uri = (cleanCycle != null && cleanCycle.isNotEmpty)
        ? Uri.parse('$baseUrl/api/v1/vitals/monitoring/directive')
            .replace(queryParameters: {'cycle_id': cleanCycle})
        : Uri.parse('$baseUrl/api/v1/vitals/monitoring/directive');

    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(timeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final decoded = json.decode(response.body);
        if (decoded is Map) {
          return Map<String, dynamic>.from(decoded);
        }
        return null;
      }
      if (response.statusCode == 404) {
        return null;
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Watch monitoring directive timed out');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Queries the active Mode 2 vitals episode (`GET /api/v1/vitals/mode2/active`).
  /// Returns null when no active Mode 2 episode exists for the cycle.
  Future<Mode2EpisodeSummaryResponse?> getActiveMode2Episode({
    String? cycleId,
    String? accessToken,
  }) async {
    final baseUri = Uri.parse('$baseUrl/api/v1/vitals/mode2/active');
    final uri = (cycleId != null && cycleId.trim().isNotEmpty)
        ? baseUri.replace(queryParameters: {'cycle_id': cycleId.trim()})
        : baseUri;
    final requestTimeout = crudTimeout;

    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final trimmed = response.body.trim();
        if (trimmed.isEmpty || trimmed == 'null') {
          return null;
        }
        final decoded = json.decode(trimmed);
        if (decoded == null) return null;
        if (decoded is Map) {
          return Mode2EpisodeSummaryResponse.fromJson(
            Map<String, dynamic>.from(decoded),
          );
        }
        return null;
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Active Mode 2 episode query timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Completes active workout session and transitions to recovery on server.
  Future<Map<String, dynamic>> postWorkoutFinish({
    required String cycleId,
    String? sessionId,
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/vitals/mode2/workout-finish');
    final payloadJson = json.encode({
      'cycle_id': cycleId,
      'session_id': ?sessionId,
    });
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('POST $uri (cycle: $cycleId, session: $sessionId)');
          return await _client.post(uri, headers: headers, body: payloadJson).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200 || response.statusCode == 201) {
        return json.decode(response.body) as Map<String, dynamic>;
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Workout finish request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Get authoritative latest vitals stream
  Future<VitalsStreamResponse> getLatestVitals(
    String cycleId, {
    bool includeSimulated = false,
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/vitals/latest').replace(queryParameters: {
      'cycle_id': cycleId,
      if (includeSimulated) 'include_simulated': 'true',
    });
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return VitalsStreamResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Latest vitals query timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// HR-03: Fetches the authoritative full-session telemetry and exact MIN/AVG/MAX
  /// statistics for a single WorkoutSession from Backend (no rolling window).
  Future<WorkoutSessionTelemetryResponseDto?> getWorkoutSessionTelemetry({
    required String cycleId,
    required String sessionId,
    String? accessToken,
  }) async {
    final cleanCycle = cycleId.trim();
    final cleanSession = sessionId.trim();
    if (cleanCycle.isEmpty || cleanSession.isEmpty) return null;

    final encodedSession = Uri.encodeComponent(cleanSession);
    final uri = Uri.parse(
      '$baseUrl/api/v1/vitals/workout/session/$encodedSession/telemetry',
    ).replace(queryParameters: {'cycle_id': cleanCycle});
    final requestTimeout = crudTimeout;

    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return WorkoutSessionTelemetryResponseDto.fromJson(data);
      }
      if (response.statusCode == 404) {
        return null;
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      return null;
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      return null;
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      return null;
    }
  }

  /// Submit raw 17-card anamnesis questionnaire answers (`POST /api/v1/client/cascade/intake/anamnesis`).
  /// Requires `cascade:intake` scope.
  /// Preserves caller-supplied [idempotencyKey] across 401 auth retries and technical retries.
  Future<AnamnesisIntakeClientResponse> submitAnamnesisIntake(
    AnamnesisIntakeRequest request, {
    String? idempotencyKey,
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/cascade/intake/anamnesis');
    final payloadJson = json.encode(request.toJson());
    final cleanKey = idempotencyKey?.trim();
    final requestTimeout = m1Timeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          if (cleanKey != null && cleanKey.isNotEmpty) {
            headers['Idempotency-Key'] = cleanKey;
          }
          _log('POST $uri (hasIdempotencyKey: ${cleanKey != null && cleanKey.isNotEmpty})');
          return await _client.post(uri, headers: headers, body: payloadJson).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = Map<String, dynamic>.from(json.decode(response.body) as Map);
        final replayHeader =
            _extractHeaderValue(response.headers, 'x-aegis-idempotent-replay');
        if (replayHeader?.toLowerCase() == 'true' &&
            data['idempotent_replay'] == null) {
          data['idempotent_replay'] = true;
        }
        return AnamnesisIntakeClientResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Anamnesis intake timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Query clinical pipeline readiness status for authenticated patient (`GET /api/v1/client/cascade/status`).
  /// Requires `cycle:read` scope.
  Future<ClientCascadeStatusResponse> getCascadeStatus({String? accessToken}) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/cascade/status');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return ClientCascadeStatusResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Cascade status request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Uploads 1 to 15 laboratory document images for server-side Vision OCR and ledger integration.
  /// (`POST /api/v1/client/cascade/intake/labs`).
  /// Requires `cascade:intake` scope.
  /// Preserves caller-supplied [idempotencyKey] across 401 auth retries and technical retries.
  Future<LabVisionIntakeClientResponse> uploadLabDocuments({
    required List<LabUploadFileItem> files,
    bool isCorrection = false,
    String? sampleDate,
    String? idempotencyKey,
    String? accessToken,
  }) async {
    // 1. Client-side pre-validation
    if (files.isEmpty) {
      throw const AegisValidationException('At least one laboratory report image page must be uploaded.');
    }
    if (files.length > 15) {
      throw AegisValidationException(
        'Maximum 15 pages allowed per laboratory upload (provided ${files.length}).',
      );
    }

    int totalBytes = 0;
    for (final file in files) {
      if (file.bytes.isEmpty) {
        throw AegisValidationException('File "${file.filename}" is empty.');
      }
      if (file.bytes.length > 10 * 1024 * 1024) {
        throw AegisValidationException(
          'File "${file.filename}" exceeds the maximum allowed size of 10 MB.',
        );
      }
      if (!LabUploadFileItem.isSupportedFormat(file.filename, file.bytes)) {
        throw AegisValidationException(
          'File "${file.filename}" has an unsupported format. Supported formats: PDF, JPEG, PNG, WEBP, HEIC.',
        );
      }
      totalBytes += file.bytes.length;
    }

    if (totalBytes > 30 * 1024 * 1024) {
      throw AegisValidationException(
        'Total upload size (${(totalBytes / (1024 * 1024)).toStringAsFixed(1)} MB) exceeds the 30 MB cumulative limit.',
      );
    }

    final uri = Uri.parse('$baseUrl/api/v1/client/cascade/intake/labs');
    final requestTimeout = ocrTimeout;
    final cleanKey = idempotencyKey?.trim();

    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final request = http.MultipartRequest('POST', uri);
          if (token != null && token.trim().isNotEmpty) {
            request.headers['Authorization'] = 'Bearer ${token.trim()}';
          }
          request.headers['Accept'] = 'application/json';
          if (cleanKey != null && cleanKey.isNotEmpty) {
            request.headers['Idempotency-Key'] = cleanKey;
          }

          if (isCorrection) {
            request.fields['is_correction'] = 'true';
          }
          if (sampleDate != null && sampleDate.trim().isNotEmpty) {
            request.fields['sample_date'] = sampleDate.trim();
          }

          for (final f in files) {
            request.files.add(
              http.MultipartFile.fromBytes(
                'files',
                f.bytes,
                filename: f.filename,
                contentType: http.MediaType.parse(f.mimeType),
              ),
            );
          }

          _log('POST (multipart) $uri with ${files.length} pages (${(totalBytes / 1024).toStringAsFixed(1)} KB, hasIdempotencyKey: ${cleanKey != null && cleanKey.isNotEmpty})');
          final streamed = await _client.send(request).timeout(requestTimeout);
          return await http.Response.fromStream(streamed).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = Map<String, dynamic>.from(json.decode(response.body) as Map);
        final replayHeader =
            _extractHeaderValue(response.headers, 'x-aegis-idempotent-replay');
        if (replayHeader?.toLowerCase() == 'true' &&
            data['idempotent_replay'] == null) {
          data['idempotent_replay'] = true;
        }
        return LabVisionIntakeClientResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Laboratory document upload timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Query laboratory ledger state and unreviewed changes indicator (`GET /api/v1/client/labs/state`).
  /// Requires `cycle:read` scope.
  /// Supports C2-D3.2 operation-level recovery query parameters (`operation_id`, `idempotency_key`, `document_fingerprint`).
  Future<LabLedgerStateResponse> getLabLedgerState({
    String? operationId,
    String? idempotencyKey,
    String? documentFingerprint,
    String? accessToken,
  }) async {
    final queryParams = <String, String>{};
    if (operationId != null && operationId.trim().isNotEmpty) {
      queryParams['operation_id'] = operationId.trim();
    }
    if (idempotencyKey != null && idempotencyKey.trim().isNotEmpty) {
      queryParams['idempotency_key'] = idempotencyKey.trim();
    }
    if (documentFingerprint != null && documentFingerprint.trim().isNotEmpty) {
      queryParams['document_fingerprint'] = documentFingerprint.trim();
    }
    final baseUri = Uri.parse('$baseUrl/api/v1/client/labs/state');
    final uri = queryParams.isNotEmpty
        ? baseUri.replace(queryParameters: queryParams)
        : baseUri;
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return LabLedgerStateResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Lab ledger state request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Query background Lab Revision & pending OCR status (`GET /api/v1/client/cascade/labs/scheduling-status`).
  /// Requires `cycle:read` scope.
  /// Supports C2-D3.2 operation-level recovery query parameters (`operation_id`, `idempotency_key`, `document_fingerprint`).
  Future<LabSchedulingStatusResponse> getLabSchedulingStatus({
    String? operationId,
    String? idempotencyKey,
    String? documentFingerprint,
    String? accessToken,
  }) async {
    final queryParams = <String, String>{};
    if (operationId != null && operationId.trim().isNotEmpty) {
      queryParams['operation_id'] = operationId.trim();
    }
    if (idempotencyKey != null && idempotencyKey.trim().isNotEmpty) {
      queryParams['idempotency_key'] = idempotencyKey.trim();
    }
    if (documentFingerprint != null && documentFingerprint.trim().isNotEmpty) {
      queryParams['document_fingerprint'] = documentFingerprint.trim();
    }
    final baseUri = Uri.parse('$baseUrl/api/v1/client/cascade/labs/scheduling-status');
    final uri = queryParams.isNotEmpty
        ? baseUri.replace(queryParameters: queryParams)
        : baseUri;
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return LabSchedulingStatusResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Lab scheduling status request timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Submits manual edits or corrections to laboratory markers (`POST /api/v1/client/cascade/labs/manual-edit`).
  /// Requires `cascade:intake` scope.
  Future<Map<String, dynamic>> submitManualLabEdit({
    required List<Map<String, dynamic>> mutations,
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/cascade/labs/manual-edit');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          headers['Content-Type'] = 'application/json';
          final body = json.encode({'mutations': mutations});
          _log('POST $uri (mutations_count=${mutations.length})');
          return await _client.post(uri, headers: headers, body: body).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        return json.decode(response.body) as Map<String, dynamic>;
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Manual lab edit request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Upload an electrocardiogram tracing image for server-side Vision ECG analysis.
  /// (`POST /api/v1/client/cascade/intake/ecg`).
  /// Requires `cascade:intake` scope.
  /// Preserves caller-supplied [idempotencyKey] across 401 auth retries and technical retries.
  Future<EcgVisionIntakeClientResponse> uploadEcgDocument({
    required EcgUploadFileItem file,
    String? recordDate,
    String? idempotencyKey,
    String? accessToken,
  }) async {
    // 1. Client-side pre-validation
    if (file.bytes.isEmpty) {
      throw const AegisValidationException('ECG file is empty.');
    }
    if (file.bytes.length > 10 * 1024 * 1024) {
      throw AegisValidationException(
        'File "${file.filename}" exceeds the maximum allowed size of 10 MB.',
      );
    }
    if (!EcgUploadFileItem.isSupportedFormat(file.filename, file.bytes)) {
      throw AegisValidationException(
        'File "${file.filename}" has an unsupported format. Supported formats: JPEG, PNG, WEBP, HEIC.',
      );
    }

    final uri = Uri.parse('$baseUrl/api/v1/client/cascade/intake/ecg');
    final requestTimeout = ecgTimeout;
    final cleanKey = idempotencyKey?.trim();

    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final request = http.MultipartRequest('POST', uri);
          if (token != null && token.trim().isNotEmpty) {
            request.headers['Authorization'] = 'Bearer ${token.trim()}';
          }
          request.headers['Accept'] = 'application/json';
          if (cleanKey != null && cleanKey.isNotEmpty) {
            request.headers['Idempotency-Key'] = cleanKey;
          }

          if (recordDate != null && recordDate.trim().isNotEmpty) {
            request.fields['record_date'] = recordDate.trim();
          }

          request.files.add(
            http.MultipartFile.fromBytes(
              'file',
              file.bytes,
              filename: file.filename,
            ),
          );

          _log('POST (multipart) $uri: file "${file.filename}" (${(file.bytes.length / 1024).toStringAsFixed(1)} KB, hasIdempotencyKey: ${cleanKey != null && cleanKey.isNotEmpty})');
          final streamed = await _client.send(request).timeout(requestTimeout);
          return await http.Response.fromStream(streamed).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = Map<String, dynamic>.from(json.decode(response.body) as Map);
        final replayHeader =
            _extractHeaderValue(response.headers, 'x-aegis-idempotent-replay');
        if (replayHeader?.toLowerCase() == 'true' &&
            data['idempotent_replay'] == null) {
          data['idempotent_replay'] = true;
        }
        return EcgVisionIntakeClientResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('ECG intake request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Query latest confirmed electrocardiogram intake record (`GET /api/v1/client/cascade/ecg/latest`).
  /// Requires `cycle:read` scope.
  /// Supports C2-D3.1 operation-level verification via optional [imageHash] and [idempotencyKey] query params.
  Future<EcgVisionIntakeClientResponse> getLatestEcg({
    String? imageHash,
    String? idempotencyKey,
    String? accessToken,
  }) async {
    final queryParams = <String, String>{};
    if (imageHash != null && imageHash.trim().isNotEmpty) {
      queryParams['image_hash'] = imageHash.trim();
    }
    if (idempotencyKey != null && idempotencyKey.trim().isNotEmpty) {
      queryParams['idempotency_key'] = idempotencyKey.trim();
    }
    final baseUri = Uri.parse('$baseUrl/api/v1/client/cascade/ecg/latest');
    final uri = queryParams.isNotEmpty
        ? baseUri.replace(queryParameters: queryParams)
        : baseUri;
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return EcgVisionIntakeClientResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Latest ECG request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Run or recover Primary Consilium for authenticated patient (`POST /api/v1/client/cascade/run-primary`).
  /// Requires `cascade:run` scope.
  /// If completed, recovers existing reports directly. If fresh un-fenced execution is requested,
  /// server blocks with HTTP 503 until distributed lease protocol is implemented in Stage 5.4E.
  Future<PrimaryConsiliumClientResponse> runPrimaryConsilium({
    String? idempotencyKey,
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/cascade/run-primary');
    final requestTimeout = consiliumTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          if (idempotencyKey != null && idempotencyKey.trim().isNotEmpty) {
            headers['Idempotency-Key'] = idempotencyKey.trim();
          }
          _log('POST $uri (idempotencyKey: $idempotencyKey)');
          return await _client.post(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return PrimaryConsiliumClientResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Primary consilium request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Run Weekly Consilium for authenticated patient (`POST /api/v1/client/cascade/run-weekly`).
  /// Requires `cascade:run` scope.
  Future<WeeklyConsiliumClientResponse> runWeeklyConsilium({
    String? cycleId,
    String? sprintId,
    String? reportDate,
    String? idempotencyKey,
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/cascade/run-weekly');
    final Map<String, dynamic> bodyMap = {};
    if (cycleId != null && cycleId.trim().isNotEmpty) {
      bodyMap['cycle_id'] = cycleId.trim();
    }
    if (sprintId != null && sprintId.trim().isNotEmpty) {
      bodyMap['sprint_id'] = sprintId.trim();
    }
    if (reportDate != null && reportDate.trim().isNotEmpty) {
      bodyMap['report_date'] = reportDate.trim();
    }
    final bodyJson = bodyMap.isNotEmpty ? json.encode(bodyMap) : null;
    final requestTimeout = consiliumTimeout;

    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          if (idempotencyKey != null && idempotencyKey.trim().isNotEmpty) {
            headers['Idempotency-Key'] = idempotencyKey.trim();
          }
          if (bodyJson != null) {
            headers['Content-Type'] = 'application/json';
          }
          _log('POST $uri (sprintId: $sprintId, idempotencyKey: $idempotencyKey)');
          return await _client
              .post(uri, headers: headers, body: bodyJson)
              .timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return WeeklyConsiliumClientResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
          'Weekly consilium request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Retrieve client-facing model reports for a cycle (`GET /api/v1/reports/client?cycle_id=...`).
  /// Requires `cycle:read` and `reports:read` scopes.
  /// Returns strictly client_facing reports. Server-only private clinical reasoning is excluded.
  Future<List<ClientModelReportResponse>> getClientReports({
    required String cycleId,
    String? reportType,
    String? accessToken,
  }) async {
    final cleanCycleId = cycleId.trim();
    if (cleanCycleId.isEmpty) {
      throw const AegisValidationException('cycleId must not be empty.');
    }
    final queryParams = <String, String>{
      'cycle_id': cleanCycleId,
    };
    if (reportType != null && reportType.trim().isNotEmpty) {
      queryParams['report_type'] = reportType.trim();
    }
    final uri = Uri.parse('$baseUrl/api/v1/reports/client').replace(
      queryParameters: queryParams,
    );
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final decoded = json.decode(response.body);
        if (decoded is! List) {
          throw const FormatException('Expected JSON list from /api/v1/reports/client');
        }
        return decoded
            .map((e) => ClientModelReportResponse.fromJson(Map<String, dynamic>.from(e as Map)))
            .toList();
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Client reports request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Retrieve a single client-facing model report by ID (`GET /api/v1/reports/client/{report_id}`).
  /// Requires `cycle:read` and `reports:read` scopes.
  Future<ClientModelReportResponse> getSingleClientReport({
    required String reportId,
    String? accessToken,
  }) async {
    final cleanReportId = reportId.trim();
    if (cleanReportId.isEmpty) {
      throw const AegisValidationException('reportId must not be empty.');
    }
    final uri = Uri.parse('$baseUrl/api/v1/reports/client/$cleanReportId');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return ClientModelReportResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Single client report request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// List doctor observation documents across all medical cycles (`GET /api/v1/client/referral/documents`).
  /// Requires `reports:read` scope.
  Future<ClientReferralDocumentListResponse> getReferralDocuments({
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/referral/documents');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return ClientReferralDocumentListResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Referral documents request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Retrieve structured detail of a doctor observation document (`GET /api/v1/client/referral/documents/{report_id}`).
  /// Requires `reports:read` scope.
  Future<ClientReferralDocumentDetailResponse> getReferralDocumentDetail(
    String reportId, {
    String? accessToken,
  }) async {
    final cleanId = reportId.trim();
    if (cleanId.isEmpty) {
      throw const AegisValidationException('reportId must not be empty.');
    }
    final uri = Uri.parse('$baseUrl/api/v1/client/referral/documents/$cleanId');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return ClientReferralDocumentDetailResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Referral document detail request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  // ===========================================================================
  // WELLNESS JOURNAL READ-ONLY ENDPOINTS (`/api/v1/client/wellness/*`)
  // ===========================================================================

  /// Fetch active medical cycle Wellness Journal (`GET /api/v1/client/wellness/journal`).
  /// Strictly read-only, patient-isolated, and server-authoritative (Week -> Day).
  Future<WellnessJournalResponse> getWellnessJournal({
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/wellness/journal');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data =
            json.decode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>;
        return WellnessJournalResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Wellness journal request timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Fetch specific daily CLIENT_FACING User Wellness Report
  /// (`GET /api/v1/client/wellness/reports/{calendar_week}/{calendar_day}`).
  Future<WellnessDailyReportDetailResponse> getWellnessDailyReport({
    required int calendarWeek,
    required int calendarDay,
    String? accessToken,
  }) async {
    final uri = Uri.parse(
      '$baseUrl/api/v1/client/wellness/reports/$calendarWeek/$calendarDay',
    );
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data =
            json.decode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>;
        return WellnessDailyReportDetailResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Wellness daily report request timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Synchronize authenticated patient's IANA timezone for Wellness Daily
  /// (`PUT /api/v1/client/wellness/timezone`).
  Future<Map<String, dynamic>> updateWellnessTimezone(
    String timezone, {
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/wellness/timezone');
    final payloadJson = json.encode({'timezone': timezone.trim()});
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('PUT $uri (timezone=${timezone.trim()})');
          return await _client
              .put(uri, headers: headers, body: payloadJson)
              .timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        return json.decode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>;
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Wellness timezone update timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Fetch minimal Wellness sync & report readiness status
  /// (`GET /api/v1/client/wellness/sync-status`).
  Future<WellnessSyncStatusResponse> getWellnessSyncStatus({
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/wellness/sync-status');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data =
            json.decode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>;
        return WellnessSyncStatusResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Wellness sync status request timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Export doctor observation document bytes (`GET /api/v1/client/referral/documents/{report_id}/export?format=pdf|docx|md`).
  /// Requires `reports:read` scope.
  Future<List<int>> exportReferralDocumentBytes(
    String reportId, {
    String format = 'pdf',
    String? accessToken,
  }) async {
    final cleanId = reportId.trim();
    if (cleanId.isEmpty) {
      throw const AegisValidationException('reportId must not be empty.');
    }
    final cleanFormat = format.trim().toLowerCase();
    final uri = Uri.parse('$baseUrl/api/v1/client/referral/documents/$cleanId/export')
        .replace(queryParameters: {'format': cleanFormat});
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        return response.bodyBytes;
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Referral document export timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Send an interactive chat turn to Athena wellness curator (`POST /api/v1/client/chat/athena`).
  /// Requires `chat:write` scope.
  /// Strictly preserves the caller's [AthenaChatRequest.idempotencyKey] across automatic 401 refresh retries
  /// and application-level network retries (e.g. after timeouts or connection drops).
  Future<AthenaChatResponse> sendAthenaMessage(
    AthenaChatRequest request, {
    String? accessToken,
  }) async {
    if (request.idempotencyKey.trim().isEmpty) {
      throw ArgumentError.value(
        request.idempotencyKey,
        'request.idempotencyKey',
        'AthenaChatRequest must possess a non-empty idempotencyKey to ensure replay safety.',
      );
    }
    final uri = Uri.parse('$baseUrl/api/v1/client/chat/athena');
    final payloadJson = json.encode(request.toJson());
    final requestTimeout = chatTimeout;

    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('POST $uri (eventType: ${request.eventType}, idempotencyKey: ${request.idempotencyKey})');
          return await _client.post(uri, headers: headers, body: payloadJson).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return AthenaChatResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Athena chat timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// List weekly and emergency Athena chat threads and rollover state (`GET /api/v1/client/chat/athena/threads`).
  /// Requires `chat:read` scope.
  Future<AthenaChatThreadListResponse> getAthenaChatThreads({
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/chat/athena/threads');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return AthenaChatThreadListResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Athena chat threads request timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Retrieve sanitized dialogue history for Athena curator (`GET /api/v1/client/chat/athena/history`).
  /// Optionally filters by [chatId] (`?chat_id=...`).
  /// Requires `chat:read` scope.
  Future<AthenaChatHistoryResponse> getAthenaHistory({
    String? chatId,
    String? accessToken,
  }) async {
    final cleanChatId = chatId?.trim();
    final baseUri = Uri.parse('$baseUrl/api/v1/client/chat/athena/history');
    final uri = (cleanChatId != null && cleanChatId.isNotEmpty)
        ? baseUri.replace(queryParameters: {'chat_id': cleanChatId})
        : baseUri;
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return AthenaChatHistoryResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Athena history request timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Retrieve authoritative server daily regular message quota status (`GET /api/v1/client/chat/athena/quota`).
  /// Requires `chat:read` scope.
  Future<AthenaDailyQuotaStatusResponse> getAthenaDailyQuota({
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/chat/athena/quota');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return AthenaDailyQuotaStatusResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Athena daily quota request timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Manual SOS confirmation and emergency Athena session initiation (`POST /api/v1/client/chat/athena/emergency/sos`).
  /// Requires `chat:write` scope.
  Future<AthenaManualSosResponse> initiateAthenaManualSos(
    AthenaManualSosRequest request, {
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/chat/athena/emergency/sos');
    final payloadJson = json.encode(request.toJson());
    final requestTimeout = chatTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log(
            'POST $uri (confirmed: ${request.confirmed}, action: ${request.action}, idempotencyKey: ${request.idempotencyKey})',
          );
          return await _client
              .post(uri, headers: headers, body: payloadJson)
              .timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return AthenaManualSosResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Athena Manual SOS request timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Explicitly close an active Athena emergency episode and archive its emergency chat
  /// (`POST /api/v1/client/chat/athena/emergency/close`).
  /// Requires `chat:write` scope.
  Future<AthenaEmergencyEpisodeCloseResponse> closeAthenaEmergencyEpisode(
    AthenaEmergencyEpisodeCloseRequest request, {
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/chat/athena/emergency/close');
    final payloadJson = json.encode(request.toJson());
    final requestTimeout = chatTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log(
            'POST $uri (episodeId: ${request.episodeId}, chatId: ${request.chatId}, initiator: ${request.closureInitiator})',
          );
          return await _client
              .post(uri, headers: headers, body: payloadJson)
              .timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return AthenaEmergencyEpisodeCloseResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException(
        'Athena emergency episode close timed out after ${_formatTimeoutLabel(requestTimeout)}',
      );
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Start a new Neo reassessment cycle for authenticated patient (`POST /api/v1/cycles/start-neo-reassessment`).
  /// Idempotently returns existing pending_reassessment cycle if already provisioned.
  Future<StartNeoReassessmentResponse> startNeoReassessment({
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/cycles/start-neo-reassessment');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('POST $uri');
          return await _client.post(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200 || response.statusCode == 201) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return StartNeoReassessmentResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Start neo reassessment timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Atomically activate prepared Neo Consilium for authenticated patient (`POST /api/v1/client/cascade/activate-neo`).
  /// Requires `cascade:run` scope. Idempotent replay returns 200.
  Future<NeoActivationResponse> activateNeoConsilium({
    String? cycleId,
    String? idempotencyKey,
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/cascade/activate-neo');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          if (idempotencyKey != null && idempotencyKey.trim().isNotEmpty) {
            headers['Idempotency-Key'] = idempotencyKey.trim();
          }
          final body = json.encode(NeoActivationRequest(cycleId: cycleId).toJson());
          _log('POST $uri (body: $body)');
          return await _client.post(uri, headers: headers, body: body).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return NeoActivationResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Activate neo consilium timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Fetches the authenticated patient's intermediate anamnesis draft (`GET /api/v1/client/anamnesis/draft`).
  /// Requires `cycle:read` scope.
  Future<AnamnesisDraftResponse> getAnamnesisDraft({
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/anamnesis/draft');
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('GET $uri');
          return await _client.get(uri, headers: headers).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return AnamnesisDraftResponse.fromJson(data);
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Anamnesis draft fetch timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  /// Saves/updates the authenticated patient's progressive anamnesis draft (`PUT /api/v1/client/anamnesis/draft`).
  /// Requires `cascade:intake` scope. Never invokes AI or logs draft contents.
  Future<AnamnesisDraftResponse> saveAnamnesisDraft(
    AnamnesisDraftPutRequest request, {
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/anamnesis/draft');
    final payloadJson = json.encode(request.toJson());
    final requestTimeout = crudTimeout;
    try {
      final response = await _sendWithAuthRetry(
        sendRequest: (token) async {
          final headers = await _buildHeaders(accessToken: token);
          _log('PUT $uri (seq: ${request.clientSequence}, card: ${request.lastCompletedCard})');
          return await _client.put(uri, headers: headers, body: payloadJson).timeout(requestTimeout);
        },
        explicitAccessToken: accessToken,
      );

      if (response.statusCode == 200) {
        final data = json.decode(response.body) as Map<String, dynamic>;
        return AnamnesisDraftResponse.fromJson(data);
      }
      if (response.statusCode == 409) {
        try {
          final decoded = json.decode(response.body);
          final detail = decoded is Map ? decoded['detail'] : null;
          if (detail is Map) {
            final serverAnswersRaw = detail['server_answers'];
            throw AnamnesisDraftConflictException(
              detail['error']?.toString() ?? 'Anamnesis draft conflict',
              responseBody: decoded,
              reason: detail['reason']?.toString() ?? 'version_conflict',
              serverDraftVersion: (detail['server_draft_version'] as num?)?.toInt() ?? 0,
              serverClientSequence: (detail['server_client_sequence'] as num?)?.toInt() ?? 0,
              serverLastCompletedCard: (detail['server_last_completed_card'] as num?)?.toInt() ?? 0,
              serverPayloadHash: detail['server_payload_hash']?.toString() ?? '',
              isFinalized: detail['is_finalized'] == true,
              serverAnswers: serverAnswersRaw is Map
                  ? Map<String, dynamic>.from(serverAnswersRaw)
                  : const <String, dynamic>{},
              updatedAtUtc: detail['updated_at_utc']?.toString(),
            );
          }
        } on AnamnesisDraftConflictException {
          rethrow;
        } catch (_) {}
      }
      _handleErrorResponse(response);
    } on TimeoutException catch (e) {
      _log('Timeout on $uri: $e');
      throw AegisTimeoutException('Anamnesis draft save timed out after ${_formatTimeoutLabel(requestTimeout)}');
    } on SocketException catch (e) {
      _log('Socket error on $uri: $e');
      throw AegisNetworkException('Network connection failed: ${e.message}');
    } on http.ClientException catch (e) {
      _log('Client error on $uri: $e');
      throw AegisNetworkException('HTTP client error: ${e.message}');
    }
  }

  // ------------------------------------------------------------------
  // NOTIF-01: User Notification FCM Token Registration & Acknowledgement
  // ------------------------------------------------------------------

  Future<void> registerNotificationPushToken({
    required String fcmToken,
    String platform = 'android',
    String? accessToken,
  }) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/notifications/device-token');
    final body = json.encode({
      'fcm_token': fcmToken.trim(),
      'platform': platform.trim().isEmpty ? 'android' : platform.trim(),
    });
    final response = await _sendWithAuthRetry(
      sendRequest: (token) async {
        final headers = await _buildHeaders(accessToken: token);
        return await _client
            .post(uri, headers: headers, body: body)
            .timeout(const Duration(seconds: 15));
      },
      explicitAccessToken: accessToken,
    );
    if (response.statusCode < 200 || response.statusCode >= 300) {
      _handleErrorResponse(response);
    }
  }

  Future<void> unregisterNotificationPushToken({String? accessToken}) async {
    final uri = Uri.parse('$baseUrl/api/v1/client/notifications/device-token');
    final response = await _sendWithAuthRetry(
      sendRequest: (token) async {
        final headers = await _buildHeaders(accessToken: token);
        return await _client
            .delete(uri, headers: headers)
            .timeout(const Duration(seconds: 10));
      },
      explicitAccessToken: accessToken,
    );
    if (response.statusCode < 200 || response.statusCode >= 300) {
      _handleErrorResponse(response);
    }
  }

  Future<void> acknowledgeNotifications(
    List<String> notificationIds, {
    String? accessToken,
  }) async {
    final cleanIds = notificationIds
        .map((e) => e.trim())
        .where((e) => e.isNotEmpty)
        .toList(growable: false);
    if (cleanIds.isEmpty) return;
    final uri = Uri.parse('$baseUrl/api/v1/client/notifications/ack');
    final body = json.encode({'notification_ids': cleanIds});
    final response = await _sendWithAuthRetry(
      sendRequest: (token) async {
        final headers = await _buildHeaders(accessToken: token);
        return await _client
            .post(uri, headers: headers, body: body)
            .timeout(const Duration(seconds: 15));
      },
      explicitAccessToken: accessToken,
    );
    if (response.statusCode < 200 || response.statusCode >= 300) {
      _handleErrorResponse(response);
    }
  }

  void close() {
    _client.close();
  }
}
