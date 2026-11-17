import 'dart:async';
import 'dart:ui';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:provider/provider.dart';

import '../services/api/vitals_api_models.dart';
import '../services/auth/auth_models.dart';
import '../services/auth/auth_session_manager.dart';
import '../services/auth/google_auth_service.dart';
import '../services/health_data_provider.dart';
import 'anamnesis_obsidian_ui.dart';

/// Full-screen Deep Obsidian / Bio-Cyan pairing route allowing patients to bind
/// their mobile device to an Aegis profile via Google Sign-In or a 6-digit
/// numeric pairing code.
///
/// Preserves Stage 5.3C-3B-3A & Stage 10 contracts:
/// - Exact 6-digit input with leading zeros preserved;
/// - Disables action button unless exactly 6 digits are provided;
/// - Auto-dismisses keyboard when the 6th digit is entered;
/// - Handles 401 (invalid/expired/reused code), 422 (format error), 429 (rate limit cooldown),
///   403 (closed beta), and network errors safely without leaking tokens or pairing codes;
/// - Provides full diagnostic status when device is already paired;
/// - Enforces confirmation before disconnecting device session;
/// - Keeps atomic re-pairing locked when manager lacks atomic migration;
/// - Safely handles virtual keyboard and screen padding.
class AegisDevicePairingModal extends StatefulWidget {
  final bool isOnboardingMode;
  final bool? allowPairingCodeOverride;

  const AegisDevicePairingModal({
    super.key,
    this.isOnboardingMode = false,
    this.allowPairingCodeOverride,
  });

  /// Displays the pairing screen as a full-screen Material route.
  static Future<void> show(BuildContext context) {
    return Navigator.of(context).push<void>(
      MaterialPageRoute<void>(
        builder: (BuildContext routeContext) {
          return const AegisDevicePairingModal();
        },
      ),
    );
  }

  @override
  State<AegisDevicePairingModal> createState() =>
      _AegisDevicePairingModalState();
}

class _AegisDevicePairingModalState extends State<AegisDevicePairingModal> {
  final TextEditingController _codeController = TextEditingController();
  final TextEditingController _deviceNameController =
      TextEditingController(text: 'Aegis Mobile Client');
  final FocusNode _codeFocusNode = FocusNode();
  final FocusNode _deviceNameFocusNode = FocusNode();

  int _previousCodeLength = 0;
  bool _isSubmitting = false;
  bool _isGoogleSubmitting = false;
  bool _isSuccess = false;
  String? _successPatientId;
  String? _errorMessage;

  Timer? _cooldownTimer;
  int _cooldownRemainingSeconds = 0;
  Timer? _autoCloseTimer;

  @override
  void initState() {
    super.initState();
    _previousCodeLength = _codeController.text.length;
    _codeController.addListener(_onCodeChanged);
    _codeFocusNode.addListener(_onFocusChanged);
    _deviceNameFocusNode.addListener(_onFocusChanged);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      final authManager = context.read<AuthSessionManager>();
      final remaining = authManager.rateLimitRemaining;
      if (remaining != null && remaining.inSeconds > 0) {
        _startCooldown(remaining);
      }
    });
  }

  void _onFocusChanged() {
    if (mounted) setState(() {});
  }

  void _onCodeChanged() {
    final currentLength = _codeController.text.length;
    final completedSixthDigit =
        _previousCodeLength < 6 && currentLength == 6;
    _previousCodeLength = currentLength;

    if (completedSixthDigit && mounted) {
      _codeFocusNode.unfocus();
      FocusScope.of(context).unfocus();
    }

    if (mounted) setState(() {});
  }

  void _startCooldown(Duration duration) {
    _cooldownTimer?.cancel();
    final seconds = duration.inSeconds > 0 ? duration.inSeconds : 60;
    setState(() {
      _isSubmitting = false;
      _cooldownRemainingSeconds = seconds;
      _errorMessage = null;
    });

    _cooldownTimer = Timer.periodic(const Duration(seconds: 1), (timer) {
      if (!mounted) {
        timer.cancel();
        return;
      }
      setState(() {
        if (_cooldownRemainingSeconds > 1) {
          _cooldownRemainingSeconds--;
        } else {
          _cooldownRemainingSeconds = 0;
          timer.cancel();
          _cooldownTimer = null;
        }
      });
    });
  }

  @override
  void dispose() {
    _codeController.removeListener(_onCodeChanged);
    _codeFocusNode.removeListener(_onFocusChanged);
    _deviceNameFocusNode.removeListener(_onFocusChanged);
    _codeController.dispose();
    _deviceNameController.dispose();
    _codeFocusNode.dispose();
    _deviceNameFocusNode.dispose();
    _cooldownTimer?.cancel();
    _autoCloseTimer?.cancel();
    super.dispose();
  }

  static String _truncate(String? value, {int maxLength = 16}) {
    if (value == null || value.isEmpty) return 'Unknown';
    if (value.length <= maxLength) return value;
    final prefix = value.substring(0, 10);
    final suffix = value.substring(value.length - 4);
    return '$prefix...$suffix';
  }

  Future<void> _submitPairing(AuthSessionManager authManager) async {
    final code = _codeController.text.trim();
    if (code.length != 6) {
      setState(() {
        _errorMessage =
            'Pairing code must be an exact 6-digit numeric string.';
      });
      return;
    }

    FocusScope.of(context).unfocus();
    setState(() {
      _isSubmitting = true;
      _errorMessage = null;
    });

    final deviceName = _deviceNameController.text.trim().isNotEmpty
        ? _deviceNameController.text.trim()
        : 'Aegis Mobile Client';

    try {
      final request = DevicePairRequest(
        pairingCode: code,
        deviceName: deviceName,
        platform: 'mobile',
      );

      final session = await authManager.pairDevice(request);

      if (!mounted) return;
      setState(() {
        _isSubmitting = false;
        _isSuccess = true;
        _successPatientId = session.patientId;
        _errorMessage = null;
      });

      if (!widget.isOnboardingMode) {
        _autoCloseTimer = Timer(const Duration(milliseconds: 1800), () {
          if (mounted) {
            Navigator.of(context).maybePop();
          }
        });
      }
    } on AegisRateLimitException catch (e) {
      if (!mounted) return;
      _startCooldown(e.retryAfter ?? const Duration(seconds: 60));
    } on AegisAuthException catch (_) {
      if (!mounted) return;
      setState(() {
        _isSubmitting = false;
        _errorMessage =
            'Invalid, expired, or already used pairing code. Please generate a new code in the portal.';
      });
      _codeController.clear();
    } on AegisValidationException catch (_) {
      if (!mounted) return;
      setState(() {
        _isSubmitting = false;
        _errorMessage =
            'Invalid code format. Pairing code must be exactly 6 digits.';
      });
    } on AegisApiException catch (e) {
      if (!mounted) return;
      final msg = (e.statusCode == 401)
          ? 'Invalid, expired, or already used pairing code. Please generate a new code in the portal.'
          : (e.statusCode == 422)
              ? 'Invalid code format. Pairing code must be exactly 6 digits.'
              : 'Connection to Aegis server failed. Please check your network and try again.';
      setState(() {
        _isSubmitting = false;
        _errorMessage = msg;
      });
      if (e.statusCode == 401) {
        _codeController.clear();
      }
    } catch (_) {
      if (!mounted) return;
      setState(() {
        _isSubmitting = false;
        _errorMessage =
            'Connection to Aegis server failed. Please check your network and try again.';
      });
    }
  }

  Future<void> _signInWithGoogle(AuthSessionManager authManager) async {
    FocusScope.of(context).unfocus();
    setState(() {
      _isGoogleSubmitting = true;
      _errorMessage = null;
    });

    try {
      final idToken = await GoogleAuthService.instance.signInAndGetIdToken();
      if (idToken == null) {
        if (mounted) {
          setState(() {
            _isGoogleSubmitting = false;
          });
        }
        return;
      }

      final deviceName = _deviceNameController.text.trim().isNotEmpty
          ? _deviceNameController.text.trim()
          : 'Aegis Mobile Client';

      final request = GoogleAuthRequest(
        idToken: idToken,
        deviceName: deviceName,
        platform: 'mobile',
      );

      final session = await authManager.authenticateWithGoogle(request);

      if (!mounted) return;
      setState(() {
        _isGoogleSubmitting = false;
        _isSuccess = true;
        _successPatientId = session.patientId;
        _errorMessage = null;
      });

      if (!widget.isOnboardingMode) {
        _autoCloseTimer = Timer(const Duration(milliseconds: 1800), () {
          if (mounted) {
            Navigator.of(context).maybePop();
          }
        });
      }
    } on GoogleOAuthConfigurationException catch (e) {
      if (!mounted) return;
      setState(() {
        _isGoogleSubmitting = false;
        _errorMessage = e.message;
      });
    } on AegisRateLimitException catch (e) {
      if (!mounted) return;
      setState(() {
        _isGoogleSubmitting = false;
      });
      _startCooldown(e.retryAfter ?? const Duration(seconds: 60));
    } on AegisTimeoutException catch (_) {
      if (!mounted) return;
      setState(() {
        _isGoogleSubmitting = false;
        _errorMessage =
            'Connection to Aegis server timed out. Please check your network and try again.';
      });
    } on AegisNetworkException catch (_) {
      if (!mounted) return;
      setState(() {
        _isGoogleSubmitting = false;
        _errorMessage =
            'Connection to Aegis server failed. Please check your network and try again.';
      });
    } on AegisApiException catch (e) {
      if (!mounted) return;
      String msg;
      if (e.statusCode == 403) {
        msg = 'Access denied. Project Aegis is currently in closed beta. '
            'Please request access from an administrator.';
      } else if (e.statusCode == 401) {
        msg = 'Google authentication rejected by server. Please try signing in again.';
      } else if (e.statusCode == 503 &&
          e.message.toLowerCase().contains('google')) {
        msg = e.message;
      } else if (e.statusCode != null) {
        msg = 'Connection to Aegis server failed (${e.statusCode}). Please try again.';
      } else {
        msg = 'Connection to Aegis server failed. Please try again.';
      }
      setState(() {
        _isGoogleSubmitting = false;
        _errorMessage = msg;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isGoogleSubmitting = false;
        _errorMessage = 'Google sign-in encountered an error: $e';
      });
    }
  }

  Future<void> _handleDisconnect(AuthSessionManager authManager) async {
    final bool? confirm = await showDialog<bool>(
      context: context,
      barrierDismissible: false,
      builder: (BuildContext dialogContext) {
        return AlertDialog(
          backgroundColor: const Color(0xFF09111A),
          shape: RoundedRectangleBorder(
            side: const BorderSide(
              color: AegisAnamnesisTokens.inlineErrorBorder,
              width: 1.2,
            ),
            borderRadius: BorderRadius.circular(16),
          ),
          title: const Text(
            'Disconnect Profile?',
            style: TextStyle(
              color: AegisAnamnesisTokens.inlineErrorBadgeText,
              fontWeight: FontWeight.w600,
            ),
          ),
          content: const Text(
            'Are you sure you want to disconnect this device from the active Aegis profile? '
            'Outbound measurement sync will be paused and unauthenticated data will be quarantined.',
            style: TextStyle(
              color: AegisAnamnesisTokens.textSecondary,
              fontSize: 13.5,
              height: 1.45,
            ),
          ),
          actions: [
            TextButton(
              key: const Key('cancel_disconnect_button'),
              onPressed: () => Navigator.pop(dialogContext, false),
              child: const Text(
                'CANCEL',
                style: TextStyle(color: AegisAnamnesisTokens.textSecondary),
              ),
            ),
            TextButton(
              key: const Key('confirm_disconnect_button'),
              onPressed: () => Navigator.pop(dialogContext, true),
              child: const Text(
                'DISCONNECT',
                style: TextStyle(
                  color: AegisAnamnesisTokens.inlineErrorBorder,
                  fontWeight: FontWeight.bold,
                ),
              ),
            ),
          ],
        );
      },
    );

    if (confirm != true || !mounted) return;

    setState(() {
      _isSubmitting = true;
      _errorMessage = null;
    });

    try {
      await authManager.revokeSession();
      if (!mounted) return;
      setState(() {
        _isSubmitting = false;
        _isSuccess = false;
        _errorMessage = null;
      });
    } catch (_) {
      if (!mounted) return;
      setState(() {
        _isSubmitting = false;
        _errorMessage =
            'Failed to revoke device session. Please check your network.';
      });
    }
  }

  bool get _isPairingCodeEnabled =>
      widget.allowPairingCodeOverride ?? !kReleaseMode;

  @override
  Widget build(BuildContext context) {
    return Consumer<AuthSessionManager>(
      builder: (context, authManager, child) {
        final session = authManager.currentSession;
        final hasSession = session != null &&
            authManager.status != AuthSessionStatus.unauthenticated &&
            !(widget.isOnboardingMode &&
                authManager.status == AuthSessionStatus.expired);

        return Scaffold(
          backgroundColor: AegisAnamnesisTokens.bgDeepObsidian,
          resizeToAvoidBottomInset: true,
          body: SafeArea(
            child: GestureDetector(
              behavior: HitTestBehavior.translucent,
              onTap: () => FocusScope.of(context).unfocus(),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  _buildTopHeader(context),
                  Expanded(
                    child: SingleChildScrollView(
                      keyboardDismissBehavior:
                          ScrollViewKeyboardDismissBehavior.onDrag,
                      padding: const EdgeInsets.fromLTRB(20, 8, 20, 20),
                      child: _isSuccess
                          ? _buildSuccessView(context)
                          : (hasSession
                              ? _buildPairedView(
                                  context, authManager, session)
                              : _buildUnpairedView(context, authManager)),
                    ),
                  ),
                ],
              ),
            ),
          ),
        );
      },
    );
  }

  Widget _buildTopHeader(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.only(top: 4, bottom: 8),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          SizedBox(
            height: 44,
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 8),
              child: Row(
                children: [
                  if (!widget.isOnboardingMode) ...[
                    IconButton(
                      key: const Key('pairing_back_button'),
                      padding: EdgeInsets.zero,
                      constraints: const BoxConstraints(
                        minWidth: 44,
                        minHeight: 44,
                      ),
                      icon: const Icon(
                        Icons.arrow_back_rounded,
                        color: AegisAnamnesisTokens.textSecondary,
                        size: 22,
                      ),
                      onPressed: () => Navigator.of(context).maybePop(),
                      tooltip: 'Back',
                    ),
                    const SizedBox(width: 4),
                  ] else
                    const SizedBox(width: 12),
                  const Expanded(
                    child: Padding(
                      padding: EdgeInsets.only(right: 12),
                      child: Text(
                        'AEGIS // TELEMETRY UPLINK',
                        key: Key('pairing_header_label'),
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          color: AegisAnamnesisTokens.stepHeaderCyan,
                          fontFamily: 'monospace',
                          fontSize: 12.5,
                          fontWeight: FontWeight.w600,
                          letterSpacing: 1.8,
                        ),
                      ),
                    ),
                  ),
                ],
              ),
            ),
          ),
          if (!widget.isOnboardingMode) ...[
            const SizedBox(height: 6),
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: 20),
              child: Semantics(
                label: 'Anamnesis completion progress',
                value: '100%',
                child: Container(
                  key: const Key('pairing_progress_bar'),
                  height: 4,
                  decoration: BoxDecoration(
                    color: AegisAnamnesisTokens.progressTrack,
                    borderRadius: BorderRadius.circular(2),
                  ),
                  alignment: Alignment.centerLeft,
                  child: FractionallySizedBox(
                    widthFactor: 1.0,
                    heightFactor: 1.0,
                    child: Container(
                      key: const Key('pairing_progress_fill'),
                      decoration: BoxDecoration(
                        color: AegisAnamnesisTokens.bioCyan,
                        borderRadius: BorderRadius.circular(2),
                        boxShadow: [
                          BoxShadow(
                            color: AegisAnamnesisTokens.bioCyan
                                .withValues(alpha: 0.55),
                            blurRadius: 8,
                            spreadRadius: 0,
                          ),
                        ],
                      ),
                    ),
                  ),
                ),
              ),
            ),
          ],
        ],
      ),
    );
  }

  Widget _buildSuccessView(BuildContext context) {
    return Container(
      key: const Key('pairing_success_banner'),
      padding: const EdgeInsets.all(20),
      decoration: BoxDecoration(
        gradient: const LinearGradient(
          begin: Alignment.topLeft,
          end: Alignment.bottomRight,
          colors: [
            AegisAnamnesisTokens.glassSelectedStart,
            AegisAnamnesisTokens.glassSelectedEnd,
          ],
        ),
        borderRadius: BorderRadius.circular(18),
        border: Border.all(
          color: AegisAnamnesisTokens.bioCyan.withValues(alpha: 0.65),
          width: 1.2,
        ),
        boxShadow: const [
          BoxShadow(
            color: AegisAnamnesisTokens.argonGlow,
            blurRadius: 16,
            spreadRadius: 0,
          ),
        ],
      ),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.center,
        children: [
          const SizedBox(height: 10),
          const Icon(
            Icons.check_circle_rounded,
            color: AegisAnamnesisTokens.bioCyan,
            size: 54,
          ),
          const SizedBox(height: 16),
          const Text(
            'DEVICE PAIRED SUCCESSFULLY',
            textAlign: TextAlign.center,
            style: TextStyle(
              color: AegisAnamnesisTokens.secondaryCyan,
              fontFamily: 'monospace',
              fontSize: 13.5,
              fontWeight: FontWeight.w700,
              letterSpacing: 1.2,
            ),
          ),
          const SizedBox(height: 10),
          Text(
            'Active profile: ${_truncate(_successPatientId)}',
            style: const TextStyle(
              color: AegisAnamnesisTokens.textPrimary,
              fontSize: 13.5,
              fontFamily: 'monospace',
            ),
          ),
          const SizedBox(height: 12),
          const Text(
            'Biometric vitals will now be automatically linked to this patient profile.',
            textAlign: TextAlign.center,
            style: TextStyle(
              color: AegisAnamnesisTokens.textSecondary,
              fontSize: 13,
              height: 1.45,
            ),
          ),
          const SizedBox(height: 24),
          Container(
            height: 52,
            width: double.infinity,
            decoration: BoxDecoration(
              borderRadius: BorderRadius.circular(26),
              gradient: const LinearGradient(
                begin: Alignment.topLeft,
                end: Alignment.bottomRight,
                colors: [
                  AegisAnamnesisTokens.ctaGradientStart,
                  AegisAnamnesisTokens.ctaGradientEnd,
                ],
              ),
              boxShadow: const [
                BoxShadow(
                  color: Color(0x5900E5FF),
                  blurRadius: 16,
                  spreadRadius: 1,
                ),
              ],
            ),
            child: ElevatedButton(
              key: const Key('pairing_success_done_button'),
              style: ElevatedButton.styleFrom(
                backgroundColor: Colors.transparent,
                shadowColor: Colors.transparent,
                surfaceTintColor: Colors.transparent,
                elevation: 0,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(26),
                ),
              ),
              onPressed: () => Navigator.of(context).maybePop(),
              child: const Text(
                'DONE',
                style: TextStyle(
                  color: AegisAnamnesisTokens.ctaDarkText,
                  fontSize: 14,
                  fontWeight: FontWeight.w700,
                  letterSpacing: 1.4,
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildPairedView(
    BuildContext context,
    AuthSessionManager authManager,
    AuthSession session,
  ) {
    final isExpired = authManager.status == AuthSessionStatus.expired;
    final isRateLimited = authManager.status == AuthSessionStatus.rateLimited;
    final statusColor = isExpired
        ? AegisAnamnesisTokens.warningText
        : (isRateLimited
            ? Colors.orangeAccent
            : AegisAnamnesisTokens.bioCyan);
    final statusText = isExpired
        ? 'Session Expired'
        : (isRateLimited ? 'Rate Limited' : 'Connected & Active');

    return Column(
      key: const Key('paired_status_view'),
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Row(
          children: [
            Icon(
              isExpired
                  ? Icons.warning_amber_rounded
                  : Icons.verified_user_rounded,
              color: statusColor,
              size: 20,
            ),
            const SizedBox(width: 8),
            const Text(
              'AEGIS CLOUD PROFILE',
              style: TextStyle(
                color: AegisAnamnesisTokens.stepHeaderCyan,
                fontFamily: 'monospace',
                fontSize: 13,
                fontWeight: FontWeight.bold,
                letterSpacing: 1.2,
              ),
            ),
          ],
        ),
        const SizedBox(height: 16),

        // Session Information Card
        Container(
          width: double.infinity,
          padding: const EdgeInsets.all(14),
          decoration: BoxDecoration(
            color: const Color(0xFF09111A),
            borderRadius: BorderRadius.circular(14),
            border: Border.all(
              color: statusColor.withValues(alpha: 0.45),
              width: 1.1,
            ),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              _buildInfoRow('Status', statusText, valueColor: statusColor),
              const Divider(color: Color(0xFF162636), height: 16),
              _buildInfoRow(
                'Profile ID',
                _truncate(session.patientId),
                isMonospace: true,
              ),
              const Divider(color: Color(0xFF162636), height: 16),
              _buildInfoRow(
                'Device ID',
                _truncate(session.deviceId),
                isMonospace: true,
              ),
              const Divider(color: Color(0xFF162636), height: 16),
              _buildInfoRow(
                'Token Expires',
                session.expiresAt.toLocal().toString().split('.').first,
                isMonospace: true,
              ),
            ],
          ),
        ),
        const SizedBox(height: 16),

        // Queue Diagnostics Card (HealthDataProvider)
        Consumer<HealthDataProvider>(
          builder: (context, healthProvider, _) {
            final cycleStatusStr = healthProvider.cycleStatus.name;
            final isConfirmed = healthProvider.isCycleConfirmedByServer;
            final cycleDisplay =
                '$cycleStatusStr (${isConfirmed ? "Confirmed" : "Unconfirmed"})';

            String syncDisplay;
            if (healthProvider.isSyncPaused) {
              syncDisplay =
                  'Paused (${healthProvider.syncPauseReason ?? "queue"})';
            } else if (healthProvider.isSyncing) {
              syncDisplay = 'Syncing...';
            } else {
              syncDisplay = 'Idle';
            }

            return Container(
              width: double.infinity,
              padding: const EdgeInsets.all(14),
              decoration: BoxDecoration(
                color: const Color(0xFF09111A),
                borderRadius: BorderRadius.circular(14),
                border: Border.all(
                  color: const Color(0xFF162636),
                  width: 1,
                ),
              ),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text(
                    'QUEUE DIAGNOSTICS',
                    style: TextStyle(
                      color: AegisAnamnesisTokens.textSecondary,
                      fontFamily: 'monospace',
                      fontSize: 10.5,
                      fontWeight: FontWeight.bold,
                      letterSpacing: 1.1,
                    ),
                  ),
                  const SizedBox(height: 10),
                  _buildInfoRow(
                    'Active Patient Pending',
                    '${healthProvider.syncPendingCount} items',
                  ),
                  const Divider(color: Color(0xFF162636), height: 16),
                  _buildInfoRow(
                    'Quarantined Items',
                    '${healthProvider.syncQuarantinedCount} items',
                  ),
                  const Divider(color: Color(0xFF162636), height: 16),
                  _buildInfoRow('Sync Status', syncDisplay),
                  const Divider(color: Color(0xFF162636), height: 16),
                  _buildInfoRow('Medical Cycle', cycleDisplay),
                ],
              ),
            );
          },
        ),
        const SizedBox(height: 16),

        if (_errorMessage != null) ...[
          _buildErrorBanner(_errorMessage!),
          const SizedBox(height: 14),
        ],

        // Action Buttons
        Row(
          children: [
            Expanded(
              child: OutlinedButton(
                key: const Key('disconnect_device_button'),
                style: OutlinedButton.styleFrom(
                  side: const BorderSide(
                    color: AegisAnamnesisTokens.inlineErrorBorder,
                    width: 1,
                  ),
                  padding: const EdgeInsets.symmetric(vertical: 13),
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12),
                  ),
                ),
                onPressed: _isSubmitting
                    ? null
                    : () => _handleDisconnect(authManager),
                child: _isSubmitting
                    ? const SizedBox(
                        height: 14,
                        width: 14,
                        child: CircularProgressIndicator(
                          strokeWidth: 2,
                          color: AegisAnamnesisTokens.inlineErrorBorder,
                        ),
                      )
                    : const Text(
                        'DISCONNECT',
                        style: TextStyle(
                          color: AegisAnamnesisTokens.inlineErrorBorder,
                          fontWeight: FontWeight.bold,
                          fontSize: 12,
                        ),
                      ),
              ),
            ),
            const SizedBox(width: 10),
            Expanded(
              child: Tooltip(
                message:
                    'Atomic profile switching without disconnecting is not supported. Please disconnect first.',
                child: OutlinedButton(
                  key: const Key('switch_profile_button'),
                  style: OutlinedButton.styleFrom(
                    side: const BorderSide(
                      color: AegisAnamnesisTokens.borderInactive,
                      width: 1,
                    ),
                    padding: const EdgeInsets.symmetric(vertical: 13),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(12),
                    ),
                  ),
                  onPressed: null,
                  child: const Text(
                    'SWITCH PROFILE',
                    style: TextStyle(
                      color: AegisAnamnesisTokens.placeholder,
                      fontWeight: FontWeight.bold,
                      fontSize: 12,
                    ),
                  ),
                ),
              ),
            ),
          ],
        ),
        const SizedBox(height: 10),
        const Text(
          'Note: Switching profiles requires disconnecting the active session first to maintain patient isolation.',
          style: TextStyle(
            color: AegisAnamnesisTokens.textMuted,
            fontSize: 11,
            fontStyle: FontStyle.italic,
            height: 1.35,
          ),
        ),
      ],
    );
  }

  Widget _buildUnpairedView(
    BuildContext context,
    AuthSessionManager authManager,
  ) {
    final bool isCodeValid = _codeController.text.trim().length == 6;
    final bool isRateLimited = _cooldownRemainingSeconds > 0;
    final bool canSubmit = isCodeValid &&
        !_isSubmitting &&
        !_isGoogleSubmitting &&
        !isRateLimited;
    final bool canGoogleSubmit =
        !_isSubmitting && !_isGoogleSubmitting && !isRateLimited;
    final bool isExpiredOnboarding = widget.isOnboardingMode &&
        authManager.status == AuthSessionStatus.expired;
    final String headingTitle =
        widget.isOnboardingMode ? 'Sign In to AEGIS' : 'Pair Aegis Profile';
    final String subtitleText = widget.isOnboardingMode
        ? (_isPairingCodeEnabled
            ? 'Continue with Google to initialize your clinical profile, or enter a 6-digit development pairing code.'
            : 'Continue with Google to initialize your clinical profile.')
        : (_isPairingCodeEnabled
            ? 'Enter the 6-digit pairing code generated from the Aegis portal or continue with Google.'
            : 'Continue with Google to link this device to your Aegis profile.');

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Text(
          headingTitle,
          style: const TextStyle(
            color: AegisAnamnesisTokens.textPrimary,
            fontSize: 28,
            fontWeight: FontWeight.w600,
            height: 1.15,
            letterSpacing: -0.3,
          ),
        ),
        const SizedBox(height: 6),
        Text(
          subtitleText,
          style: const TextStyle(
            color: AegisAnamnesisTokens.textSecondary,
            fontSize: 13.5,
            height: 1.4,
          ),
        ),
        if (isExpiredOnboarding) ...[
          const SizedBox(height: 12),
          _buildErrorBanner(
            'Your session has expired. Please sign in again to continue.',
          ),
        ],
        const SizedBox(height: 16),

        // Glass HUD Google Sign-In Card Button
        _buildGoogleSignInCard(
          authManager: authManager,
          canGoogleSubmit: canGoogleSubmit,
        ),
        if (!_isPairingCodeEnabled) ...[
          if (isRateLimited) ...[
            const SizedBox(height: 12),
            _buildRateLimitBanner(),
          ],
          if (_errorMessage != null) ...[
            const SizedBox(height: 12),
            _buildErrorBanner(_errorMessage!),
          ],
        ],
        if (_isPairingCodeEnabled) ...[
          const SizedBox(height: 16),

          // Divider
          const Row(
            children: [
              Expanded(
                child: Divider(
                  color: Color(0xFF162636),
                  thickness: 1,
                  height: 1,
                ),
              ),
              Padding(
                padding: EdgeInsets.symmetric(horizontal: 12),
                child: Text(
                  'OR USE 6-DIGIT CODE',
                  style: TextStyle(
                    color: AegisAnamnesisTokens.textMuted,
                    fontFamily: 'monospace',
                    fontSize: 11,
                    fontWeight: FontWeight.w600,
                    letterSpacing: 1.3,
                  ),
                ),
              ),
              Expanded(
                child: Divider(
                  color: Color(0xFF162636),
                  thickness: 1,
                  height: 1,
                ),
              ),
            ],
          ),
          const SizedBox(height: 14),

          // 6-Cell Pairing Code Section
          _buildSixCellPairingCodeInput(),
          const SizedBox(height: 16),

          // Shared Matte Container: Device Name + Pair Device CTA
          Container(
            key: const Key('pairing_device_panel'),
            padding: const EdgeInsets.all(16),
            decoration: BoxDecoration(
              color: const Color(0xFF09111A),
              borderRadius: BorderRadius.circular(18),
              border: Border.all(
                color: const Color(0xFF162636),
                width: 1.0,
              ),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                const Text(
                  'DEVICE NAME',
                  style: TextStyle(
                    color: AegisAnamnesisTokens.textSecondary,
                    fontFamily: 'monospace',
                    fontSize: 11,
                    fontWeight: FontWeight.w700,
                    letterSpacing: 1.3,
                  ),
                ),
                const SizedBox(height: 8),
                _buildDeviceNameInputWell(),
                if (isRateLimited) ...[
                  const SizedBox(height: 12),
                  _buildRateLimitBanner(),
                ],
                if (_errorMessage != null) ...[
                  const SizedBox(height: 12),
                  _buildErrorBanner(_errorMessage!),
                ],
                const SizedBox(height: 14),
                _buildPairDeviceButton(
                  authManager: authManager,
                  canSubmit: canSubmit,
                ),
              ],
            ),
          ),
          const SizedBox(height: 12),
          const Text(
            'Security notice: Pairing codes are single-use and valid for 10 minutes. '
            'Unauthenticated vitals remain isolated in local quarantine.',
            style: TextStyle(
              color: AegisAnamnesisTokens.textMuted,
              fontSize: 11.5,
              height: 1.4,
            ),
          ),
        ],
      ],
    );
  }

  Widget _buildGoogleSignInCard({
    required AuthSessionManager authManager,
    required bool canGoogleSubmit,
  }) {
    final bool isActive = canGoogleSubmit || _isGoogleSubmitting;

    return Container(
      decoration: BoxDecoration(
        borderRadius: BorderRadius.circular(14),
        boxShadow: isActive
            ? const [
                BoxShadow(
                  color: AegisAnamnesisTokens.argonGlow, // #00E5FF @ 12%
                  blurRadius: 12,
                  spreadRadius: 0,
                ),
              ]
            : const [],
      ),
      child: ClipRRect(
        borderRadius: BorderRadius.circular(14),
        child: BackdropFilter(
          filter: ImageFilter.blur(sigmaX: 12, sigmaY: 12),
          child: Container(
            decoration: BoxDecoration(
              borderRadius: BorderRadius.circular(14),
              color: isActive
                  ? null
                  : AegisAnamnesisTokens.cardSurfaceUnselected,
              gradient: isActive
                  ? const LinearGradient(
                      begin: Alignment.topLeft,
                      end: Alignment.bottomRight,
                      colors: [
                        Color(0xD90D222B), // #0D222B @ 85%
                        Color(0xD909131C), // #09131C @ 85%
                      ],
                    )
                  : null,
              border: Border.all(
                color: isActive
                    ? AegisAnamnesisTokens.argonBorder // #00E5FF @ 45%
                    : AegisAnamnesisTokens.borderInactive,
                width: 1.2,
              ),
            ),
            child: SizedBox(
              width: double.infinity,
              child: ElevatedButton(
                key: const Key('continue_with_google_button'),
                style: ElevatedButton.styleFrom(
                  backgroundColor: Colors.transparent,
                  disabledBackgroundColor: Colors.transparent,
                  shadowColor: Colors.transparent,
                  surfaceTintColor: Colors.transparent,
                  elevation: 0,
                  foregroundColor: AegisAnamnesisTokens.textPrimary,
                  disabledForegroundColor: AegisAnamnesisTokens.textMuted,
                  padding: const EdgeInsets.symmetric(
                    horizontal: 16,
                    vertical: 15,
                  ),
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(14),
                  ),
                ),
                onPressed: canGoogleSubmit
                    ? () => _signInWithGoogle(authManager)
                    : null,
                child: _isGoogleSubmitting
                    ? const Row(
                        mainAxisAlignment: MainAxisAlignment.center,
                        children: [
                          SizedBox(
                            width: 16,
                            height: 16,
                            child: CircularProgressIndicator(
                              strokeWidth: 2,
                              color: AegisAnamnesisTokens.bioCyan,
                            ),
                          ),
                          SizedBox(width: 10),
                          Flexible(
                            child: Text(
                              'SIGNING IN WITH GOOGLE...',
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(
                                color: AegisAnamnesisTokens.secondaryCyan,
                                fontFamily: 'monospace',
                                fontWeight: FontWeight.w700,
                                fontSize: 12.5,
                                letterSpacing: 0.9,
                              ),
                            ),
                          ),
                        ],
                      )
                    : Row(
                        mainAxisAlignment: MainAxisAlignment.center,
                        children: [
                          Container(
                            width: 28,
                            height: 28,
                            decoration: BoxDecoration(
                              shape: BoxShape.circle,
                              color: canGoogleSubmit
                                  ? AegisAnamnesisTokens.bioCyan
                                      .withValues(alpha: 0.12)
                                  : Colors.transparent,
                              border: Border.all(
                                color: canGoogleSubmit
                                    ? AegisAnamnesisTokens.bioCyan
                                        .withValues(alpha: 0.40)
                                    : AegisAnamnesisTokens.borderInactive,
                                width: 1,
                              ),
                            ),
                            child: Icon(
                              Icons.account_circle_outlined,
                              size: 18,
                              color: canGoogleSubmit
                                  ? AegisAnamnesisTokens.secondaryCyan
                                  : AegisAnamnesisTokens.textMuted,
                            ),
                          ),
                          const SizedBox(width: 12),
                          Flexible(
                            child: Text(
                              'Continue with Google',
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(
                                color: canGoogleSubmit
                                    ? AegisAnamnesisTokens.textPrimary
                                    : AegisAnamnesisTokens.textMuted,
                                fontSize: 15,
                                fontWeight: FontWeight.w600,
                                letterSpacing: 0.2,
                              ),
                            ),
                          ),
                        ],
                      ),
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildSixCellPairingCodeInput() {
    final String text = _codeController.text;
    final bool hasFocus = _codeFocusNode.hasFocus;
    final int activeIndex = text.length.clamp(0, 5);

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        const Row(
          mainAxisAlignment: MainAxisAlignment.spaceBetween,
          children: [
            Text(
              'PAIRING CODE',
              style: TextStyle(
                color: AegisAnamnesisTokens.stepHeaderCyan,
                fontFamily: 'monospace',
                fontSize: 11,
                fontWeight: FontWeight.w700,
                letterSpacing: 1.3,
              ),
            ),
            Text(
              '6 DIGITS',
              style: TextStyle(
                color: AegisAnamnesisTokens.textMuted,
                fontFamily: 'monospace',
                fontSize: 10.5,
                fontWeight: FontWeight.w600,
                letterSpacing: 1.1,
              ),
            ),
          ],
        ),
        const SizedBox(height: 10),
        LayoutBuilder(
          builder: (context, constraints) {
            final double cellGap = constraints.maxWidth < 310 ? 6.0 : 8.0;
            return Stack(
              alignment: Alignment.center,
              children: [
                IgnorePointer(
                  child: Row(
                    key: const Key('pairing_code_cells_row'),
                    children: [
                      for (int i = 0; i < 6; i++) ...[
                        if (i > 0) SizedBox(width: cellGap),
                        Expanded(
                          child: _buildPairingDigitCell(
                            index: i,
                            digit: i < text.length ? text[i] : null,
                            isActiveCell: hasFocus &&
                                (text.length < 6 ? i == activeIndex : i == 5),
                          ),
                        ),
                      ],
                    ],
                  ),
                ),
                Positioned.fill(
                  child: Semantics(
                    label: '6-digit pairing code',
                    textField: true,
                    child: TextSelectionTheme(
                      data: const TextSelectionThemeData(
                        selectionColor: Colors.transparent,
                        selectionHandleColor: AegisAnamnesisTokens.bioCyan,
                      ),
                      child: TextField(
                        key: const Key('pairing_code_input'),
                        controller: _codeController,
                        focusNode: _codeFocusNode,
                        keyboardType: TextInputType.number,
                        textInputAction: TextInputAction.done,
                        autofillHints: const [AutofillHints.oneTimeCode],
                        cursorColor: Colors.transparent,
                        cursorWidth: 0,
                        showCursor: false,
                        maxLines: 1,
                        style: const TextStyle(
                          color: Colors.transparent,
                          fontSize: 22,
                          letterSpacing: 12,
                        ),
                        inputFormatters: [
                          FilteringTextInputFormatter.digitsOnly,
                          LengthLimitingTextInputFormatter(6),
                        ],
                        onSubmitted: (_) {
                          _codeFocusNode.unfocus();
                          FocusScope.of(context).unfocus();
                        },
                        decoration: const InputDecoration(
                          border: InputBorder.none,
                          enabledBorder: InputBorder.none,
                          focusedBorder: InputBorder.none,
                          filled: false,
                          counterText: '',
                          contentPadding: EdgeInsets.symmetric(vertical: 14),
                        ),
                      ),
                    ),
                  ),
                ),
              ],
            );
          },
        ),
      ],
    );
  }

  Widget _buildPairingDigitCell({
    required int index,
    required String? digit,
    required bool isActiveCell,
  }) {
    final bool isFilled = digit != null;
    final Color borderColor;
    final double borderWidth;

    if (isActiveCell) {
      borderColor = AegisAnamnesisTokens.bioCyan;
      borderWidth = 1.5;
    } else if (isFilled) {
      borderColor = AegisAnamnesisTokens.bioCyan.withValues(alpha: 0.55);
      borderWidth = 1.2;
    } else {
      borderColor = AegisAnamnesisTokens.inputBorderInactive;
      borderWidth = 1.0;
    }

    return AnimatedContainer(
      key: Key('pairing_code_cell_$index'),
      duration: const Duration(milliseconds: 140),
      curve: Curves.easeOutCubic,
      height: 56,
      decoration: BoxDecoration(
        color: AegisAnamnesisTokens.inputWellBg, // #050A0F
        borderRadius: BorderRadius.circular(12),
        border: Border.all(
          color: borderColor,
          width: borderWidth,
        ),
        boxShadow: isActiveCell
            ? [
                BoxShadow(
                  color: AegisAnamnesisTokens.bioCyan.withValues(alpha: 0.22),
                  blurRadius: 10,
                  spreadRadius: 0,
                ),
              ]
            : const [],
      ),
      child: Stack(
        alignment: Alignment.center,
        children: [
          Text(
            digit ?? '0',
            style: TextStyle(
              fontFamily: 'monospace',
              fontSize: 22,
              fontWeight: FontWeight.w700,
              color: isFilled
                  ? AegisAnamnesisTokens.bioCyan
                  : const Color(0xFF2A3B4C),
            ),
          ),
          if (isActiveCell && !isFilled)
            Positioned(
              bottom: 9,
              child: Container(
                width: 14,
                height: 2,
                decoration: BoxDecoration(
                  color: AegisAnamnesisTokens.bioCyan,
                  borderRadius: BorderRadius.circular(1),
                ),
              ),
            ),
        ],
      ),
    );
  }

  Widget _buildDeviceNameInputWell() {
    final bool isFocused = _deviceNameFocusNode.hasFocus;

    return AnimatedContainer(
      duration: const Duration(milliseconds: 180),
      curve: Curves.easeOutCubic,
      decoration: BoxDecoration(
        color: AegisAnamnesisTokens.inputWellBg, // #050A0F
        borderRadius: BorderRadius.circular(AegisAnamnesisTokens.inputRadius),
        border: Border.all(
          color: isFocused
              ? AegisAnamnesisTokens.bioCyan
              : AegisAnamnesisTokens.inputBorderInactive,
          width: isFocused ? 1.2 : 1.0,
        ),
        boxShadow: isFocused
            ? [
                BoxShadow(
                  color: AegisAnamnesisTokens.bioCyan.withValues(alpha: 0.16),
                  blurRadius: 10,
                  spreadRadius: 0,
                ),
              ]
            : const [],
      ),
      child: ClipRRect(
        borderRadius: BorderRadius.circular(AegisAnamnesisTokens.inputRadius),
        child: Stack(
          children: [
            TextField(
              key: const Key('device_name_input'),
              controller: _deviceNameController,
              focusNode: _deviceNameFocusNode,
              textInputAction: TextInputAction.done,
              onSubmitted: (_) {
                _deviceNameFocusNode.unfocus();
                FocusScope.of(context).unfocus();
              },
              style: const TextStyle(
                color: AegisAnamnesisTokens.textPrimary,
                fontSize: 14,
                fontWeight: FontWeight.w500,
              ),
              decoration: const InputDecoration(
                hintText: 'Aegis Mobile Client',
                hintStyle: TextStyle(
                  color: AegisAnamnesisTokens.placeholder,
                  fontSize: 13.5,
                ),
                border: InputBorder.none,
                isDense: true,
                contentPadding: EdgeInsets.symmetric(
                  horizontal: 14,
                  vertical: 14,
                ),
              ),
            ),
            Positioned(
              left: 0,
              right: 0,
              bottom: 0,
              child: AnimatedContainer(
                duration: const Duration(milliseconds: 180),
                curve: Curves.easeOutCubic,
                height: isFocused ? 1.5 : 0.0,
                color: isFocused
                    ? AegisAnamnesisTokens.bioCyan
                    : Colors.transparent,
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildPairDeviceButton({
    required AuthSessionManager authManager,
    required bool canSubmit,
  }) {
    final bool isActiveVisual = canSubmit || _isSubmitting;

    return AnimatedContainer(
      duration: const Duration(milliseconds: 180),
      curve: Curves.easeOutCubic,
      height: 56,
      decoration: BoxDecoration(
        borderRadius: BorderRadius.circular(28),
        color: isActiveVisual ? null : const Color(0xFF121E2B),
        border: isActiveVisual
            ? null
            : Border.all(
                color: AegisAnamnesisTokens.borderInactive,
                width: 1.0,
              ),
        gradient: isActiveVisual
            ? const LinearGradient(
                begin: Alignment.topLeft,
                end: Alignment.bottomRight,
                colors: [
                  AegisAnamnesisTokens.ctaGradientStart, // #26F0FF
                  AegisAnamnesisTokens.ctaGradientEnd, // #00C4E0
                ],
              )
            : null,
        boxShadow: isActiveVisual
            ? const [
                BoxShadow(
                  color: Color(0x5900E5FF), // #00E5FF @ 35%
                  blurRadius: 16,
                  spreadRadius: 1,
                  offset: Offset.zero,
                ),
                BoxShadow(
                  color: Color(0x2E00E5FF), // #00E5FF @ 18%
                  blurRadius: 30,
                  spreadRadius: 0,
                  offset: Offset(0, 3),
                ),
              ]
            : const [],
      ),
      child: SizedBox(
        width: double.infinity,
        height: 56,
        child: ElevatedButton(
          key: const Key('pair_device_button'),
          style: ElevatedButton.styleFrom(
            backgroundColor: Colors.transparent,
            disabledBackgroundColor: Colors.transparent,
            shadowColor: Colors.transparent,
            surfaceTintColor: Colors.transparent,
            elevation: 0,
            shape: RoundedRectangleBorder(
              borderRadius: BorderRadius.circular(28),
            ),
          ),
          onPressed: canSubmit ? () => _submitPairing(authManager) : null,
          child: _isSubmitting
              ? const Row(
                  key: Key('pairing_in_flight_indicator'),
                  mainAxisAlignment: MainAxisAlignment.center,
                  children: [
                    SizedBox(
                      width: 16,
                      height: 16,
                      child: CircularProgressIndicator(
                        strokeWidth: 2,
                        color: AegisAnamnesisTokens.ctaDarkText,
                      ),
                    ),
                    SizedBox(width: 10),
                    Flexible(
                      child: Text(
                        'PAIRING DEVICE...',
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          color: AegisAnamnesisTokens.ctaDarkText,
                          fontWeight: FontWeight.w700,
                          fontSize: 13.5,
                          letterSpacing: 1.2,
                        ),
                      ),
                    ),
                  ],
                )
              : Text(
                  'PAIR DEVICE',
                  style: TextStyle(
                    color: canSubmit
                        ? AegisAnamnesisTokens.ctaDarkText
                        : AegisAnamnesisTokens.textMuted,
                    fontWeight: FontWeight.w700,
                    fontSize: 15,
                    letterSpacing: 1.6,
                  ),
                ),
        ),
      ),
    );
  }

  Widget _buildRateLimitBanner() {
    return Container(
      key: const Key('pairing_rate_limit_banner'),
      width: double.infinity,
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: AegisAnamnesisTokens.warningBg,
        borderRadius: BorderRadius.circular(12),
        border: Border.all(
          color: AegisAnamnesisTokens.warningBorder,
          width: 1.0,
        ),
      ),
      child: Row(
        children: [
          const Icon(
            Icons.timer_outlined,
            color: AegisAnamnesisTokens.warningText,
            size: 17,
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Text(
              'Rate limit active. Please wait $_cooldownRemainingSeconds s before retrying.',
              style: const TextStyle(
                color: AegisAnamnesisTokens.textPrimary,
                fontSize: 12,
                height: 1.35,
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildErrorBanner(String message) {
    return Container(
      key: const Key('pairing_error_banner'),
      width: double.infinity,
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: AegisAnamnesisTokens.inlineErrorBadgeBg,
        borderRadius: BorderRadius.circular(12),
        border: Border.all(
          color: AegisAnamnesisTokens.inlineErrorBorder,
          width: 1.1,
        ),
        boxShadow: const [
          BoxShadow(
            color: AegisAnamnesisTokens.inlineErrorGlow,
            blurRadius: 10,
            spreadRadius: 0,
          ),
        ],
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Padding(
            padding: EdgeInsets.only(top: 1),
            child: Icon(
              Icons.error_outline_rounded,
              color: AegisAnamnesisTokens.inlineErrorBadgeText,
              size: 17,
            ),
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Text(
              message,
              style: const TextStyle(
                color: AegisAnamnesisTokens.textPrimary,
                fontSize: 12,
                height: 1.35,
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildInfoRow(
    String label,
    String value, {
    Color? valueColor,
    bool isMonospace = false,
  }) {
    return Row(
      mainAxisAlignment: MainAxisAlignment.spaceBetween,
      children: [
        Flexible(
          child: Text(
            label,
            overflow: TextOverflow.ellipsis,
            style: const TextStyle(
              color: AegisAnamnesisTokens.textSecondary,
              fontSize: 12,
            ),
          ),
        ),
        const SizedBox(width: 8),
        Flexible(
          child: Text(
            value,
            textAlign: TextAlign.right,
            overflow: TextOverflow.ellipsis,
            style: TextStyle(
              color: valueColor ?? AegisAnamnesisTokens.textPrimary,
              fontSize: 12,
              fontWeight: FontWeight.w600,
              fontFamily: isMonospace ? 'monospace' : null,
            ),
          ),
        ),
      ],
    );
  }
}
