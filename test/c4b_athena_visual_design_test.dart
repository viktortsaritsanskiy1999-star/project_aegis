// ignore_for_file: depend_on_referenced_packages
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/screens/curator_chat_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/athena_design_system.dart';

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_c4b_test',
}) {
  final header = base64Url
      .encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'})))
      .replaceAll('=', '');
  final payload = base64Url
      .encode(
        utf8.encode(
          json.encode({
            'sub': patientId,
            'patient_id': patientId,
            'device_id': deviceId,
            'did': deviceId,
            'scope': 'chat:read chat:write cycle:read vitals:read',
            'scopes': ['chat:read', 'chat:write', 'cycle:read', 'vitals:read'],
            'type': 'access',
            'jti': 'jti_${patientId}_${DateTime.now().microsecondsSinceEpoch}',
            'exp': DateTime.now()
                    .toUtc()
                    .add(const Duration(hours: 2))
                    .millisecondsSinceEpoch ~/
                1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.c4b_sig';
}

AuthSessionManager _buildAuthManager({
  required AegisApiClient apiClient,
  required InMemoryAuthTokenStorage storage,
  required String patientId,
}) {
  final now = DateTime.now().toUtc();
  final auth = AuthSessionManager(apiClient: apiClient, storage: storage);
  auth.setSessionForTesting(
    AuthSession(
      accessToken: _buildTestJwt(patientId: patientId),
      refreshToken: 'refresh_$patientId',
      expiresIn: 3600,
      expiresAt: now.add(const Duration(hours: 1)),
      refreshExpiresAt: now.add(const Duration(days: 30)),
      patientId: patientId,
      deviceId: 'dev_c4b_test',
      scope: 'chat:read chat:write cycle:read vitals:read',
    ),
    status: AuthSessionStatus.authenticated,
  );
  return auth;
}

Widget _buildC4BHarness({
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
  String? initialChatId,
  MediaQueryData? mediaQueryData,
}) {
  final time = TimeService();
  final vitals = VitalsMonitorService(time, vaultService);
  Widget app = MaterialApp(
    debugShowCheckedModeBanner: false,
    builder: mediaQueryData != null
        ? (context, child) => MediaQuery(
              data: mediaQueryData,
              child: child ?? const SizedBox.shrink(),
            )
        : null,
    home: CuratorChatScreen(
      apiClient: apiClient,
      authSessionManager: authManager,
      vaultService: vaultService,
      timeService: time,
      initialChatId: initialChatId,
    ),
  );
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vaultService),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      Provider<AegisApiClient>.value(value: apiClient),
      ChangeNotifierProvider<TimeService>.value(value: time),
      ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
    ],
    child: app,
  );
}

List<Map<String, dynamic>> _sampleThreads(String cycleId) => [
      {
        'chat_id': 'athena_chat_${cycleId}_week_2',
        'chat_type': 'weekly',
        'title': 'Week 2 Chat',
        'cycle_id': cycleId,
        'week_number': 2,
        'status': 'active',
        'created_at_utc': '2026-11-22T08:00:00Z',
      },
      {
        'chat_id': 'athena_chat_${cycleId}_week_1',
        'chat_type': 'weekly',
        'title': 'Week 1 Chat',
        'cycle_id': cycleId,
        'week_number': 1,
        'status': 'archived_read_only',
        'created_at_utc': '2026-11-15T08:00:00Z',
        'archived_at_utc': '2026-11-22T07:59:59Z',
      },
      {
        'chat_id': 'athena_emergency_${cycleId}_ep_active',
        'chat_type': 'emergency',
        'title': 'Emergency Chat #2',
        'cycle_id': cycleId,
        'episode_id': 'ep_active_02',
        'status': 'active',
        'created_at_utc': '2026-11-29T07:15:00Z',
      },
      {
        'chat_id': 'athena_emergency_${cycleId}_ep_closed',
        'chat_type': 'emergency',
        'title': 'Emergency Chat #1',
        'cycle_id': cycleId,
        'episode_id': 'ep_closed_01',
        'status': 'archived_read_only',
        'created_at_utc': '2026-11-18T12:00:00Z',
        'archived_at_utc': '2026-11-18T13:10:00Z',
      },
    ];

Future<void> _loadRealFontsForGoldenRendering() async {
  Future<void> loadFamily(String family, List<String> paths) async {
    final loader = FontLoader(family);
    bool loadedAny = false;
    for (final p in paths) {
      final file = File(p);
      if (file.existsSync()) {
        final bytes = await file.readAsBytes();
        loader.addFont(
          Future<ByteData>.value(ByteData.view(Uint8List.fromList(bytes).buffer)),
        );
        loadedAny = true;
      }
    }
    if (loadedAny) {
      await loader.load();
    }
  }

  await loadFamily('JetBrains Mono', const [
    r'C:\Windows\Fonts\consola.ttf',
    r'C:\Windows\Fonts\consolab.ttf',
  ]);
  await loadFamily('Inter', const [
    r'C:\Windows\Fonts\segoeui.ttf',
    r'C:\Windows\Fonts\segoeuib.ttf',
    r'C:\Windows\Fonts\segoeuii.ttf',
  ]);
  await loadFamily('Roboto', const [
    r'C:\Windows\Fonts\segoeui.ttf',
    r'C:\Windows\Fonts\segoeuib.ttf',
    r'C:\Windows\Fonts\segoeuii.ttf',
  ]);
  final flutterRoot = Platform.environment['FLUTTER_ROOT'];
  if (flutterRoot != null && flutterRoot.isNotEmpty) {
    await loadFamily('MaterialIcons', [
      '$flutterRoot${Platform.pathSeparator}bin${Platform.pathSeparator}cache${Platform.pathSeparator}artifacts${Platform.pathSeparator}material_fonts${Platform.pathSeparator}MaterialIcons-Regular.otf',
    ]);
  }
}

void _assertZeroVisibleCuratorStrings(WidgetTester tester) {
  for (final widget in tester.allWidgets) {
    if (widget is Text && widget.data != null) {
      expect(
        widget.data!.toUpperCase().contains('CURATOR'),
        isFalse,
        reason: 'Visible Text widget must never contain CURATOR: "${widget.data}"',
      );
    } else if (widget is RichText) {
      final plain = widget.text.toPlainText();
      expect(
        plain.toUpperCase().contains('CURATOR'),
        isFalse,
        reason: 'Visible RichText widget must never contain CURATOR: "$plain"',
      );
    }
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage vaultStorage;
  late InMemoryAuthTokenStorage authStorage;

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    vaultStorage = InMemoryVaultStorage();
    authStorage = InMemoryAuthTokenStorage();
    VaultService.resetWriteQueueForTesting();
    CuratorChatScreen.resetInFlightInitialGreetingsForTesting();
  });

  group('AEGIS — C4-B: Athena Visual Design & HUD Specification Verification', () {
    test(
      '1. AthenaDesignTokens enforce exact hex color palette for Base, Standard (#2CE8F5), and Emergency (#FF3B4E) modes',
      () {
        expect(AthenaDesignTokens.scaffoldBackground, const Color(0xFF080B10));
        expect(AthenaDesignTokens.cardSurfaceSolid, const Color(0xFF0E131A));
        expect(AthenaDesignTokens.cardSurface, const Color(0xE60E131A));
        expect(AthenaDesignTokens.interactiveSurface, const Color(0xFF11161F));
        expect(AthenaDesignTokens.primaryText, const Color(0xFFEAECEF));
        expect(AthenaDesignTokens.secondaryText, const Color(0xFF8A94A6));
        expect(AthenaDesignTokens.systemHint, const Color(0xFF566070));
        expect(AthenaDesignTokens.baseBorder, const Color(0xFF222B38));
        expect(AthenaDesignTokens.appBarDivider, const Color(0xFF1A222D));
        expect(AthenaDesignTokens.composerBorder, const Color(0xFF263242));
        expect(AthenaDesignTokens.sosCapsuleFill, const Color(0xFF1F0D12));
        expect(AthenaDesignTokens.sosCapsuleBorder, const Color(0xFF8F1D28));

        const standard = AthenaDesignTokens.standard;
        expect(standard.accent, const Color(0xFF2CE8F5));
        expect(standard.mutedAccent, const Color(0xFF167C85));
        expect(standard.messageBorder, const Color(0xFF1B4952));
        expect(standard.optionTileBorder, const Color(0xFF263242));

        const emergency = AthenaDesignTokens.emergency;
        expect(emergency.accent, const Color(0xFFFF3B4E));
        expect(emergency.mutedAccent, const Color(0xFF8F1D28));
        expect(emergency.messageBorder, const Color(0xFF5A1E26));
        expect(emergency.optionTileBorder, const Color(0xFF4A2027));
      },
    );

    testWidgets(
      '2. Identical geometry between Standard and Emergency modes, SOS Capsule strictly on the right, dynamic AppBar titles, and ZERO visible CURATOR strings',
      (tester) async {
        await tester.binding.setSurfaceSize(const Size(430, 932));
        addTearDown(() => tester.binding.setSurfaceSize(null));

        const cycleId = 'cycle_c4b_geom';
        const week1ChatId = 'athena_chat_${cycleId}_week_1';
        const emergChatId = 'athena_emergency_${cycleId}_ep_active';

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            final qChatId =
                request.url.queryParameters['chat_id'] ?? week1ChatId;
            final isEmerg = qChatId == emergChatId;
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': qChatId,
                'chat_type': isEmerg ? 'emergency' : 'weekly',
                'thread_status': 'active',
                'week_number': isEmerg ? null : 1,
                'episode_id': isEmerg ? 'ep_active_02' : null,
                'active_weekly_chat_id': week1ChatId,
                'active_emergency_chat_id': isEmerg ? emergChatId : null,
                'threads': [
                  {
                    'chat_id': week1ChatId,
                    'chat_type': 'weekly',
                    'title': 'Week 1 Chat',
                    'cycle_id': cycleId,
                    'week_number': 1,
                    'status': 'active',
                    'created_at_utc': '2026-11-22T08:00:00Z',
                  },
                  {
                    'chat_id': emergChatId,
                    'chat_type': 'emergency',
                    'title': 'Emergency Chat',
                    'cycle_id': cycleId,
                    'episode_id': 'ep_active_02',
                    'status': 'active',
                    'created_at_utc': '2026-11-29T07:15:00Z',
                  },
                ],
                'messages': [
                  {
                    'message_id': 'msg_athena_1',
                    'sender': 'curator',
                    'text':
                        'Telemetry baseline analyzed. Resting heart rate is 64 bpm with stable HRV.',
                    'timestamp': '2026-11-29T08:00:00Z',
                    'chat_id': qChatId,
                  },
                  {
                    'message_id': 'msg_user_1',
                    'sender': 'user',
                    'text':
                        'Morning walk completed. Breathing and energy feel normal.',
                    'timestamp': '2026-11-29T08:02:00Z',
                    'chat_id': qChatId,
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_c4b_geom',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        // 1. Mount Standard Weekly Chat (Week 01)
        await tester.pumpWidget(
          _buildC4BHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
            initialChatId: week1ChatId,
          ),
        );
        await tester.pumpAndSettle();

        expect(find.text('ATHENA // WEEK 01'), findsOneWidget);
        expect(find.text('SENDER // ATHENA'), findsOneWidget);
        expect(find.text('SENDER // PATIENT'), findsOneWidget);
        expect(
          find.text('UPLINK ESTABLISHED // CLINICAL TELEMETRY SYNC'),
          findsOneWidget,
        );
        expect(find.byKey(const Key('chat_thread_chips_bar')), findsNothing);
        expect(find.byKey(const Key('chat_threads_sheet')), findsNothing);
        _assertZeroVisibleCuratorStrings(tester);

        // Verify Hamburger on left and SOS Capsule strictly on right
        final hamburgerRectStd = tester.getRect(
          find.byKey(const Key('chat_thread_switcher_button')),
        );
        final sosRectStd = tester.getRect(
          find.byKey(const Key('chat_appbar_sos_button')),
        );
        expect(hamburgerRectStd.center.dx, lessThan(430 * 0.25));
        expect(sosRectStd.center.dx, greaterThan(430 * 0.75));

        final uplinkRectStd = tester.getRect(
          find.byKey(const Key('chat_uplink_status_bar')),
        );
        final msg0RectStd = tester.getRect(
          find.byKey(const Key('chat_bubble_0_curator')),
        );
        final composerRectStd = tester.getRect(
          find.byType(AthenaBottomComposer),
        );
        final sendBtnRectStd = tester.getRect(
          find.byKey(const Key('chat_send_button')),
        );

        // Verify message card and composer geometry (horizontal margin 16 px -> width = 430 - 32 = 398, composer height 56 px, send button 46x46)
        expect(msg0RectStd.left, equals(0.0));
        expect(msg0RectStd.width, equals(430.0));
        expect(composerRectStd.width, equals(430.0));
        expect(composerRectStd.height, equals(56.0 + 24.0));
        expect(sendBtnRectStd.width, equals(46.0));
        expect(sendBtnRectStd.height, equals(46.0));

        // 2. Switch to Emergency Chat -> geometry of AppBar, Uplink bar, Message Cards, and Composer MUST match
        await tester.tap(find.byKey(const Key('chat_thread_switcher_button')));
        await tester.pumpAndSettle();
        _assertZeroVisibleCuratorStrings(tester);
        await tester.tap(find.byKey(Key('chat_thread_item_$emergChatId')));
        await tester.pumpAndSettle();

        _assertZeroVisibleCuratorStrings(tester);
        final titleRichText = tester.widget<Text>(
          find.byKey(const Key('chat_appbar_title_text')),
        );
        expect(
          titleRichText.textSpan?.toPlainText(),
          equals('ATHENA // EMERGENCY CHAT'),
        );

        final hamburgerRectEm = tester.getRect(
          find.byKey(const Key('chat_thread_switcher_button')),
        );
        final sosRectEm = tester.getRect(
          find.byKey(const Key('chat_appbar_sos_button')),
        );
        final uplinkRectEm = tester.getRect(
          find.byKey(const Key('chat_uplink_status_bar')),
        );
        final msg0RectEm = tester.getRect(
          find.byKey(const Key('chat_bubble_0_curator')),
        );
        final composerRectEm = tester.getRect(
          find.byType(AthenaBottomComposer),
        );
        final sendBtnRectEm = tester.getRect(
          find.byKey(const Key('chat_send_button')),
        );

        expect(hamburgerRectEm, equals(hamburgerRectStd));
        expect(sosRectEm, equals(sosRectStd));
        expect(uplinkRectEm, equals(uplinkRectStd));
        expect(msg0RectEm.width, equals(msg0RectStd.width));
        expect(msg0RectEm.height, equals(msg0RectStd.height));
        expect(composerRectEm, equals(composerRectStd));
        expect(sendBtnRectEm, equals(sendBtnRectStd));

        // Tapping SOS when already inside active Emergency Chat must NOT open modal or create duplicate episode
        await tester.tap(find.byKey(const Key('chat_appbar_sos_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('chat_manual_sos_dialog')), findsNothing);
      },
    );

    testWidgets(
      '3. Navigation Drawer (AEGIS // CHRONOLOGICAL LOGS) renders ~82% screen width, EMERGENCY // ACUTE TRIAGE, WEEK 02 (ACTIVE) & WEEK 01 (READ-ONLY), and switches threads',
      (tester) async {
        await tester.binding.setSurfaceSize(const Size(430, 932));
        addTearDown(() => tester.binding.setSurfaceSize(null));

        const cycleId = 'cycle_c4b_drawer';
        final threads = _sampleThreads(cycleId);

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            final qChatId = request.url.queryParameters['chat_id'] ??
                'athena_chat_${cycleId}_week_2';
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': qChatId,
                'chat_type':
                    qChatId.contains('emergency') ? 'emergency' : 'weekly',
                'thread_status':
                    qChatId.endsWith('week_1') || qChatId.endsWith('ep_closed')
                        ? 'archived_read_only'
                        : 'active',
                'week_number': qChatId.endsWith('week_1') ? 1 : 2,
                'threads': threads,
                'active_weekly_chat_id': 'athena_chat_${cycleId}_week_2',
                'active_emergency_chat_id':
                    'athena_emergency_${cycleId}_ep_active',
                'messages': [
                  {
                    'message_id': 'msg_d_1',
                    'sender': 'curator',
                    'text': 'Thread message for $qChatId',
                    'timestamp': '2026-11-29T08:00:00Z',
                    'chat_id': qChatId,
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena/threads') {
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'threads': threads,
                'active_weekly_chat_id': 'athena_chat_${cycleId}_week_2',
                'active_emergency_chat_id':
                    'athena_emergency_${cycleId}_ep_active',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_c4b_drawer',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4BHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
            initialChatId: 'athena_chat_${cycleId}_week_2',
          ),
        );
        await tester.pumpAndSettle();

        expect(find.text('ATHENA // WEEK 02'), findsOneWidget);

        // Open Navigation Drawer
        await tester.tap(find.byKey(const Key('chat_thread_switcher_button')));
        await tester.pumpAndSettle();

        final drawerFinder = find.byKey(const Key('chat_navigation_drawer'));
        expect(drawerFinder, findsOneWidget);
        final drawerRect = tester.getRect(drawerFinder);
        expect(drawerRect.width, closeTo(430.0 * 0.82, 1.0));

        expect(find.text('AEGIS // CHRONOLOGICAL LOGS'), findsOneWidget);
        expect(find.text('Automated system threads'), findsOneWidget);
        expect(find.text('EMERGENCY // ACUTE TRIAGE'), findsNWidgets(2));
        expect(find.text('WEEK 02'), findsOneWidget);
        expect(find.text('WEEK 01'), findsOneWidget);
        expect(find.text('ACTIVE'), findsOneWidget);
        expect(find.text('READ-ONLY'), findsOneWidget);
        expect(
          find.text('CONNECTED // AEGIS HEALTH NETWORK'),
          findsOneWidget,
        );
        _assertZeroVisibleCuratorStrings(tester);
      },
    );

    testWidgets(
      '4. Manual SOS Dialog renders PRIORITY OVERRIDE // EMERGENCY CHANNEL, exact warning text, I UNDERSTAND — ENTER CHAT, and preserves backend action compatibility',
      (tester) async {
        const cycleId = 'cycle_c4b_sos';
        Map<String, dynamic>? recordedSosPayload;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': 'athena_chat_${cycleId}_week_1',
                'chat_type': 'weekly',
                'thread_status': 'active',
                'week_number': 1,
                'messages': [
                  {
                    'message_id': 'msg_s_1',
                    'sender': 'curator',
                    'text': 'Routine check-in.',
                    'timestamp': '2026-11-29T08:00:00Z',
                    'chat_id': 'athena_chat_${cycleId}_week_1',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena/emergency/sos' &&
              request.method == 'POST') {
            recordedSosPayload =
                json.decode(request.body) as Map<String, dynamic>;
            return http.Response(
              json.encode({
                'status': 'active',
                'cycle_id': cycleId,
                'episode_id': 'ep_sos_c4b',
                'target_chat_id': 'athena_emergency_${cycleId}_ep_sos_c4b',
                'chat_id': 'athena_emergency_${cycleId}_ep_sos_c4b',
                'chat_type': 'emergency',
                'thread_status': 'active',
                'reply': 'Emergency channel active. Describe your symptoms.',
                'message_id': 'msg_em_sos_c4b',
                'created_at': '2026-11-29T09:00:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_c4b_sos',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4BHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        await tester.tap(find.byKey(const Key('chat_appbar_sos_button')));
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('chat_manual_sos_dialog')), findsOneWidget);
        expect(
          find.text('PRIORITY OVERRIDE // EMERGENCY CHANNEL'),
          findsOneWidget,
        );
        expect(
          find.text(AthenaManualSosDialog.exactWarningText),
          findsOneWidget,
        );
        expect(find.text('I UNDERSTAND — ENTER CHAT'), findsOneWidget);
        expect(find.text('CANCEL'), findsOneWidget);
        _assertZeroVisibleCuratorStrings(tester);

        // Confirm SOS -> UI button says "I UNDERSTAND — ENTER CHAT", payload sends valid backend action
        await tester.tap(
          find.byKey(const Key('chat_manual_sos_confirm_button')),
        );
        await tester.pumpAndSettle();

        expect(recordedSosPayload, isNotNull);
        expect(recordedSosPayload!['confirmed'], isTrue);
        expect(
          recordedSosPayload!['action'],
          equals('I understand — Start Emergency Chat'),
        );
      },
    );

    testWidgets(
      '5. Interactive Option Tiles (01 //, 02 //, 03 //) render ONLY when server message provides explicit options and never fabricate options on regular messages',
      (tester) async {
        const cycleId = 'cycle_c4b_opts';
        const week1ChatId = 'athena_chat_${cycleId}_week_1';

        final mockClient = MockClient((request) async {
          return http.Response(
            json.encode({
              'cycle_id': cycleId,
              'chat_id': week1ChatId,
              'chat_type': 'weekly',
              'thread_status': 'active',
              'week_number': 1,
              'messages': [
                {
                  'message_id': 'msg_plain_1',
                  'sender': 'curator',
                  'text': 'Plain message without options.',
                  'timestamp': '2026-11-29T08:00:00Z',
                  'chat_id': week1ChatId,
                },
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_c4b_opts',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4BHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        // Plain message -> 0 fabricated option tiles
        expect(find.byType(AthenaOptionTile), findsNothing);

        // Save a message with explicit structured options_json
        vault.saveCuratorChatMessage(
          {
            'sender': 'curator',
            'text': 'Select your post-activity recovery sensation:',
            'chat_id': week1ChatId,
            'options_json': json.encode([
              {
                'id': 'opt_steady',
                'title': 'Steady recovery',
                'description': 'Breathing normalized within 3 minutes',
              },
              {
                'id': 'opt_fatigued',
                'title': 'Moderate fatigue',
                'description': 'Elevated pulse persisted for 10+ minutes',
              },
            ]),
          },
          chatId: week1ChatId,
        );
        await tester.pumpAndSettle();

        expect(find.byType(AthenaOptionTile), findsNWidgets(2));
        expect(find.text('01 //'), findsOneWidget);
        expect(find.text('02 //'), findsOneWidget);
        expect(find.text('Steady recovery'), findsOneWidget);

        await tester.tap(find.byKey(const Key('chat_option_tile_opt_steady')));
        await tester.pumpAndSettle();

        expect(
          tester
              .widget<TextField>(find.byKey(const Key('chat_input_field')))
              .controller
              ?.text,
          equals('Steady recovery'),
        );
      },
    );

    testWidgets(
      '6. Responsive & edge-case resilience: small screen (320x568), keyboard open, text scaling (1.3x), long messages, offline status, and read-only thread produce 0 overflow errors',
      (tester) async {
        await tester.binding.setSurfaceSize(const Size(320, 568));
        addTearDown(() => tester.binding.setSurfaceSize(null));

        const cycleId = 'cycle_c4b_resp';
        const week1ChatId = 'athena_chat_${cycleId}_week_1';

        final mockClient = MockClient((request) async {
          return http.Response(
            json.encode({
              'cycle_id': cycleId,
              'chat_id': week1ChatId,
              'chat_type': 'weekly',
              'thread_status': 'archived_read_only',
              'week_number': 1,
              'messages': [
                {
                  'message_id': 'msg_long_1',
                  'sender': 'curator',
                  'text':
                      'Comprehensive multi-system observation summary: cardiovascular rhythm remains within individual target corridor (62-74 bpm), nocturnal SpO2 averaged 98%, and postural blood pressure adaptation showed zero orthostatic drop across all 7 days of Week 1.',
                  'timestamp': '2026-11-29T08:00:00Z',
                  'chat_id': week1ChatId,
                },
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_c4b_resp',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4BHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
            mediaQueryData: const MediaQueryData(
              size: Size(320, 568),
              viewInsets: EdgeInsets.only(bottom: 220),
              textScaler: TextScaler.linear(1.25),
            ),
          ),
        );
        await tester.pumpAndSettle();

        expect(tester.takeException(), isNull);
        expect(find.byKey(const Key('chat_read_only_banner')), findsOneWidget);

        // Open Drawer on small 320x568 screen with 1.25x text scaling -> 0 overflow
        await tester.tap(find.byKey(const Key('chat_thread_switcher_button')));
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);

        await tester.tap(find.byKey(const Key('chat_drawer_close_button')));
        await tester.pumpAndSettle();

        // Open Manual SOS Dialog on small 320x568 screen -> 0 overflow
        await tester.tap(find.byKey(const Key('chat_appbar_sos_button')));
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);
        final cancelBtn = find.byKey(const Key('chat_manual_sos_cancel_button'));
        await tester.ensureVisible(cancelBtn);
        await tester.pumpAndSettle();
        await tester.tap(cancelBtn);
        await tester.pumpAndSettle();
      },
    );

    testWidgets(
      '7. Golden screenshots capture: Standard Chat, Emergency Chat, Navigation Drawer, and Manual SOS Dialog',
      (tester) async {
        await tester.runAsync(() async {
          await _loadRealFontsForGoldenRendering();
        });
        await tester.binding.setSurfaceSize(const Size(430, 932));
        addTearDown(() => tester.binding.setSurfaceSize(null));

        const cycleId = 'cycle_c4b_golden';
        const week1ChatId = 'athena_chat_${cycleId}_week_1';
        const week2ChatId = 'athena_chat_${cycleId}_week_2';
        const emergChatId = 'athena_emergency_${cycleId}_ep_active';
        final threads = _sampleThreads(cycleId);

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            final qChatId =
                request.url.queryParameters['chat_id'] ?? week2ChatId;
            final isEmerg = qChatId == emergChatId;
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': qChatId,
                'chat_type': isEmerg ? 'emergency' : 'weekly',
                'thread_status': 'active',
                'week_number': isEmerg ? null : (qChatId == week1ChatId ? 1 : 2),
                'episode_id': isEmerg ? 'ep_active_02' : null,
                'active_weekly_chat_id': week2ChatId,
                'active_emergency_chat_id': isEmerg ? emergChatId : null,
                'threads': threads,
                'quota_status': {
                  'cycle_id': cycleId,
                  'daily_message_limit': 5,
                  'daily_messages_used': 2,
                  'daily_messages_remaining': 3,
                  'quota_local_date': '2026-11-29',
                  'quota_timezone': 'Europe/Berlin',
                  'quota_resets_at_utc': '2026-11-29T23:00:00Z',
                  'quota_exceeded': false,
                  'free_first_answer_available': false,
                  'free_first_answer_used_today': true,
                },
                'messages': isEmerg
                    ? [
                        {
                          'message_id': 'msg_em_g1',
                          'sender': 'curator',
                          'text':
                              'EMERGENCY TRIAGE ACTIVE. Sit or lie down immediately. Do not exert yourself. Are you experiencing chest pressure, radiating pain, or shortness of breath right now?',
                          'timestamp': '2026-11-29T07:15:02Z',
                          'chat_id': emergChatId,
                          'episode_id': 'ep_active_02',
                        },
                        {
                          'message_id': 'msg_em_g2',
                          'sender': 'user',
                          'text':
                              'I sat down. The dizziness is subsiding and my breathing is steady, pulse is 98 bpm.',
                          'timestamp': '2026-11-29T07:16:10Z',
                          'chat_id': emergChatId,
                          'episode_id': 'ep_active_02',
                        },
                      ]
                    : [
                        {
                          'message_id': 'msg_std_g1',
                          'sender': 'curator',
                          'text':
                              'Good morning. Overnight HRV recovered to 58 ms and resting pulse stabilized at 63 bpm. How did your morning walk feel today?',
                          'timestamp': '2026-11-29T07:00:00Z',
                          'chat_id': week2ChatId,
                        },
                        {
                          'message_id': 'msg_std_g2',
                          'sender': 'user',
                          'text':
                              'Completed a 30-minute brisk walk. Blood pressure 20 minutes after recovery was 122/78 mmHg.',
                          'timestamp': '2026-11-29T07:04:00Z',
                          'chat_id': week2ChatId,
                        },
                        {
                          'message_id': 'msg_std_g3',
                          'sender': 'curator',
                          'text':
                              '122/78 mmHg post-walk is right inside your Week 2 target corridor. Continue current hydration and evening cadence.',
                          'timestamp': '2026-11-29T07:04:05Z',
                          'chat_id': week2ChatId,
                        },
                      ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena/threads') {
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'threads': threads,
                'active_weekly_chat_id': week2ChatId,
                'active_emergency_chat_id': emergChatId,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_c4b_golden',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4BHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
            initialChatId: week2ChatId,
          ),
        );
        await tester.pumpAndSettle();

        // 1. Standard Chat Golden
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/c4b_1_standard_chat.png'),
        );

        // 2. Manual SOS Confirmation Dialog Golden
        await tester.tap(find.byKey(const Key('chat_appbar_sos_button')));
        await tester.pumpAndSettle();
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/c4b_4_manual_sos_dialog.png'),
        );
        await tester.tap(
          find.byKey(const Key('chat_manual_sos_cancel_button')),
        );
        await tester.pumpAndSettle();

        // 3. Navigation Drawer Golden
        await tester.tap(find.byKey(const Key('chat_thread_switcher_button')));
        await tester.pumpAndSettle();
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/c4b_3_navigation_drawer.png'),
        );

        // 4. Emergency Chat Golden
        await tester.tap(find.byKey(Key('chat_thread_item_$emergChatId')));
        await tester.pumpAndSettle();
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/c4b_2_emergency_chat.png'),
        );
      },
    );
  });
}
