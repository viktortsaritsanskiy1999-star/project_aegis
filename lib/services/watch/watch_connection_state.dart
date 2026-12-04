import 'package:flutter/foundation.dart';

/// Honest smartwatch / Health Connect link state surfaced in the AEGIS UI.
/// Never fakes an active/connected watch when permissions or sensors are absent.
enum WatchConnectionStatus {
  /// Platform or OS does not support Health Connect / smartwatch integration.
  unavailable,

  /// Health Connect is available on device, but no permissions/link have been set up.
  disconnected,

  /// Health Connect is available, but required read permissions are missing or denied.
  permissionsRequired,

  /// Android Health Connect permissions are granted (Contour A).
  healthConnectLinked,

  /// Live Wear OS companion node is actively connected (Contour B, S4-S5).
  watchLiveConnected,

  /// Previously linked, but no fresh telemetry has been synchronized for > 24h.
  stale,
}

/// Immutable snapshot describing the real connection state of the smartwatch
/// integration layer for the currently active patient session.
@immutable
class WatchConnectionState {
  final WatchConnectionStatus status;
  final DateTime? lastSyncAtUtc;
  final String? sourceName;
  final String? deviceName;
  final List<String> grantedPermissions;
  final bool hasHeartRatePermission;
  final bool hasSpo2Permission;
  final bool samsungHealthInstalled;
  final String? statusMessage;

  const WatchConnectionState({
    required this.status,
    this.lastSyncAtUtc,
    this.sourceName,
    this.deviceName,
    this.grantedPermissions = const <String>[],
    this.hasHeartRatePermission = false,
    this.hasSpo2Permission = false,
    this.samsungHealthInstalled = false,
    this.statusMessage,
  });

  const WatchConnectionState.disconnected({
    this.samsungHealthInstalled = false,
    this.statusMessage,
  })  : status = WatchConnectionStatus.disconnected,
        lastSyncAtUtc = null,
        sourceName = null,
        deviceName = null,
        grantedPermissions = const <String>[],
        hasHeartRatePermission = false,
        hasSpo2Permission = false;

  const WatchConnectionState.unavailable({
    this.statusMessage,
  })  : status = WatchConnectionStatus.unavailable,
        lastSyncAtUtc = null,
        sourceName = null,
        deviceName = null,
        grantedPermissions = const <String>[],
        hasHeartRatePermission = false,
        hasSpo2Permission = false,
        samsungHealthInstalled = false;

  const WatchConnectionState.permissionsRequired({
    this.grantedPermissions = const <String>[],
    this.hasHeartRatePermission = false,
    this.hasSpo2Permission = false,
    this.samsungHealthInstalled = false,
    this.statusMessage,
  })  : status = WatchConnectionStatus.permissionsRequired,
        lastSyncAtUtc = null,
        sourceName = 'Health Connect',
        deviceName = null;

  bool get isLinked =>
      status == WatchConnectionStatus.healthConnectLinked ||
      status == WatchConnectionStatus.watchLiveConnected;

  bool get isLive => status == WatchConnectionStatus.watchLiveConnected;

  /// Compact Obsidian Glass top-bar pill label.
  String get pillLabel {
    switch (status) {
      case WatchConnectionStatus.watchLiveConnected:
        return 'SMART WATCH  •  LIVE';
      case WatchConnectionStatus.healthConnectLinked:
        return 'SMART WATCH  •  LINKED';
      case WatchConnectionStatus.stale:
        return 'SMART WATCH  •  STALE';
      case WatchConnectionStatus.permissionsRequired:
        return 'SMART WATCH  •  SETUP';
      case WatchConnectionStatus.disconnected:
      case WatchConnectionStatus.unavailable:
        return 'SMART WATCH  •  OFFLINE';
    }
  }

  WatchConnectionState copyWith({
    WatchConnectionStatus? status,
    DateTime? lastSyncAtUtc,
    bool clearLastSyncAtUtc = false,
    String? sourceName,
    String? deviceName,
    bool clearDeviceName = false,
    List<String>? grantedPermissions,
    bool? hasHeartRatePermission,
    bool? hasSpo2Permission,
    bool? samsungHealthInstalled,
    String? statusMessage,
  }) {
    return WatchConnectionState(
      status: status ?? this.status,
      lastSyncAtUtc:
          clearLastSyncAtUtc ? null : (lastSyncAtUtc ?? this.lastSyncAtUtc),
      sourceName: sourceName ?? this.sourceName,
      deviceName: clearDeviceName ? null : (deviceName ?? this.deviceName),
      grantedPermissions: grantedPermissions ?? this.grantedPermissions,
      hasHeartRatePermission:
          hasHeartRatePermission ?? this.hasHeartRatePermission,
      hasSpo2Permission: hasSpo2Permission ?? this.hasSpo2Permission,
      samsungHealthInstalled:
          samsungHealthInstalled ?? this.samsungHealthInstalled,
      statusMessage: statusMessage ?? this.statusMessage,
    );
  }

  @override
  bool operator ==(Object other) {
    if (identical(this, other)) return true;
    return other is WatchConnectionState &&
        other.status == status &&
        other.lastSyncAtUtc == lastSyncAtUtc &&
        other.sourceName == sourceName &&
        other.deviceName == deviceName &&
        listEquals(other.grantedPermissions, grantedPermissions) &&
        other.hasHeartRatePermission == hasHeartRatePermission &&
        other.hasSpo2Permission == hasSpo2Permission &&
        other.samsungHealthInstalled == samsungHealthInstalled &&
        other.statusMessage == statusMessage;
  }

  @override
  int get hashCode => Object.hash(
        status,
        lastSyncAtUtc,
        sourceName,
        deviceName,
        Object.hashAll(grantedPermissions),
        hasHeartRatePermission,
        hasSpo2Permission,
        samsungHealthInstalled,
        statusMessage,
      );
}
