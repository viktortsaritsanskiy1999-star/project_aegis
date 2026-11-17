import 'dart:async';
import 'package:flutter/foundation.dart';
import 'package:google_sign_in/google_sign_in.dart';

/// Typed exception thrown when Google Sign-In OAuth configuration is missing
/// or incomplete on the current build (e.g., missing `AEGIS_GOOGLE_SERVER_CLIENT_ID`).
class GoogleOAuthConfigurationException implements Exception {
  final String message;

  const GoogleOAuthConfigurationException(this.message);

  @override
  String toString() => 'GoogleOAuthConfigurationException: $message';
}

/// Abstract contract for Google Sign-In interaction in Project Aegis.
/// Allows clean dependency injection and mocking for unit/widget tests.
abstract class IGoogleAuthService {
  /// Initiates the Google Sign-In flow and returns the OpenID Connect ID Token.
  /// Returns `null` if the user cancelled the selection dialog.
  Future<String?> signInAndGetIdToken();

  /// Signs the user out of Google Sign-In.
  Future<void> signOut();
}

/// Production implementation of [IGoogleAuthService] wrapping [GoogleSignIn].
class GoogleAuthService implements IGoogleAuthService {
  static IGoogleAuthService? _customInstance;

  /// Global or mock instance used across the app.
  static IGoogleAuthService get instance => _customInstance ?? _defaultInstance;

  /// Sets a custom or mock instance (e.g. during testing).
  static set instance(IGoogleAuthService? custom) {
    _customInstance = custom;
  }

  static const String environmentServerClientId =
      String.fromEnvironment('AEGIS_GOOGLE_SERVER_CLIENT_ID');

  static final GoogleAuthService _defaultInstance = GoogleAuthService._();

  final GoogleSignIn _googleSignIn;
  bool _isInitialized = false;
  final String? _serverClientId;

  GoogleAuthService._({GoogleSignIn? googleSignIn, String? serverClientId})
      : _googleSignIn = googleSignIn ?? GoogleSignIn.instance,
        _serverClientId = (serverClientId != null && serverClientId.trim().isNotEmpty)
            ? serverClientId.trim()
            : (environmentServerClientId.trim().isNotEmpty
                ? environmentServerClientId.trim()
                : null);

  /// Factory constructor allowing injection of custom [GoogleSignIn] client or [serverClientId].
  factory GoogleAuthService({GoogleSignIn? googleSignIn, String? serverClientId}) {
    return GoogleAuthService._(
      googleSignIn: googleSignIn,
      serverClientId: serverClientId,
    );
  }

  /// Ensures [GoogleSignIn.instance.initialize] has been called.
  Future<void> ensureInitialized() async {
    if (_isInitialized) return;
    try {
      await _googleSignIn.initialize(
        serverClientId: _serverClientId,
      );
      _isInitialized = true;
    } on GoogleSignInException catch (e) {
      debugPrint(
        '[GoogleAuthService] Initialize error: ${e.code} - ${e.description}',
      );
      if (e.code == GoogleSignInExceptionCode.clientConfigurationError ||
          e.code == GoogleSignInExceptionCode.providerConfigurationError) {
        throw GoogleOAuthConfigurationException(
          'Google Sign-In OAuth configuration error (${e.code.name}): '
          '${e.description ?? "Verify Android SHA-1 fingerprint, package name com.hai.aegis, and AEGIS_GOOGLE_SERVER_CLIENT_ID."}',
        );
      }
      rethrow;
    } catch (e) {
      debugPrint('[GoogleAuthService] Initialize error: $e');
      rethrow;
    }
  }

  @override
  Future<String?> signInAndGetIdToken() async {
    if (_serverClientId == null || _serverClientId.isEmpty) {
      throw const GoogleOAuthConfigurationException(
        'Google Sign-In is not configured on this build (missing AEGIS_GOOGLE_SERVER_CLIENT_ID).',
      );
    }
    try {
      debugPrint('[GoogleAuthService] Initiating Google Sign-In...');
      await ensureInitialized();

      final account = await _googleSignIn.authenticate(
        scopeHint: const <String>['email', 'openid'],
      );

      final idToken = account.authentication.idToken;

      if (idToken == null || idToken.trim().isEmpty) {
        debugPrint('[GoogleAuthService] Error: GoogleSignIn did not return an idToken.');
        throw const GoogleOAuthConfigurationException(
          'Google Sign-In did not issue an ID token. Verify OAuth client configuration.',
        );
      }

      debugPrint('[GoogleAuthService] Successfully acquired Google ID Token.');
      return idToken.trim();
    } on GoogleSignInException catch (e) {
      if (e.code == GoogleSignInExceptionCode.canceled ||
          e.code == GoogleSignInExceptionCode.interrupted) {
        debugPrint('[GoogleAuthService] User cancelled Google Sign-In (${e.code}).');
        return null;
      }
      if (e.code == GoogleSignInExceptionCode.clientConfigurationError ||
          e.code == GoogleSignInExceptionCode.providerConfigurationError) {
        debugPrint(
          '[GoogleAuthService] Google OAuth configuration error: ${e.code} - ${e.description}',
        );
        throw GoogleOAuthConfigurationException(
          'Google Sign-In OAuth configuration error (${e.code.name}): '
          '${e.description ?? "Verify Android SHA-1 fingerprint, package name com.hai.aegis, and AEGIS_GOOGLE_SERVER_CLIENT_ID."}',
        );
      }
      debugPrint('[GoogleAuthService] Google Sign-In exception: ${e.code} - ${e.description}');
      rethrow;
    } catch (e) {
      debugPrint('[GoogleAuthService] Google Sign-In failed with error: $e');
      rethrow;
    }
  }

  @override
  Future<void> signOut() async {
    try {
      await _googleSignIn.signOut();
      debugPrint('[GoogleAuthService] Signed out of Google.');
    } catch (e) {
      debugPrint('[GoogleAuthService] Google signOut error: $e');
    }
  }
}
