import 'package:aegis_health/models/health_dashboard_models.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/widgets/health_dashboard_focus_controller.dart';
import 'package:aegis_health/widgets/health_dashboard_scene.dart';
import 'package:aegis_health/widgets/organ_glow_painter.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

Map<String, ClientModelReportResponse> _buildSampleReports({
  required String cycleId,
  required Map<OrganSystemId, SystemStatus> statuses,
  required String textPrefix,
}) {
  final result = <String, ClientModelReportResponse>{};
  for (final id in OrganSystemId.values) {
    final status = statuses[id] ?? SystemStatus.noData;
    final hasText = status != SystemStatus.noData;
    result[id.vaultLegacyKey] = ClientModelReportResponse(
      reportId: 'rep_${cycleId}_${id.canonicalId}',
      cycleId: cycleId,
      model: 'gemini-neon',
      reportType: 'system_user_report_${id.vaultLegacyKey}',
      version: 2,
      createdAt: DateTime.utc(2026, 12, 1),
      content: ClientReportContent(
        title: '${id.displayName} Overview',
        summary: hasText
            ? '$textPrefix ${id.displayName}: stable functional markers and steady physiological adaptation.'
            : '',
        reportDate: '2026-12-01',
        systemKey: id.vaultLegacyKey,
        dashboardSystemId: id.canonicalId,
        systemStatus: status.name,
        metrics: <String, dynamic>{
          'system_status': status.name,
          'dashboard_system_id': id.canonicalId,
        },
      ),
    );
  }
  return result;
}

void main() {
  group('C4-G.3 Clinical HUD & Backend Data Integration', () {
    testWidgets(
      'all 8 capsules open ClinicalSystemHud with matching status + Neon conclusion, 100%->35% glow dim, ClipRect/Align (no Transform.scale), and smooth close',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        final controller = HealthDashboardFocusController(vsync: tester);
        addTearDown(controller.dispose);

        final reports = _buildSampleReports(
          cycleId: 'cycle_init_1',
          statuses: kDebugMockDashboardStatuses,
          textPrefix: 'Neon clinical synthesis for',
        );
        final resolvedData = resolveDashboardSystemDataFromReports(
          cachedSystemReports: reports,
          activeCycleId: 'cycle_init_1',
        );
        final resolvedStatuses = <OrganSystemId, SystemStatus>{
          for (final e in resolvedData.entries) e.key: e.value.status,
        };

        await tester.pumpWidget(
          MaterialApp(
            debugShowCheckedModeBanner: false,
            home: Scaffold(
              backgroundColor: HealthDashboardPalette.bgPrimary,
              body: HealthDashboardView(
                systemStatuses: resolvedStatuses,
                systemData: resolvedData,
                focusController: controller,
              ),
            ),
          ),
        );
        await tester.pump();

        expect(find.byKey(const Key('clinical_system_hud')), findsNothing);

        for (final config in kOrganSystemConfigs) {
          final expectedData = resolvedData[config.id]!;

          await tester.tap(
            find.byKey(Key('dashboard_capsule_${config.id.canonicalId}')),
          );
          await tester.pump();
          expect(controller.phase, HealthDashboardFocusPhase.focusing);

          // At 420ms: camera focused, organ at peak 100% glow, horizontal axis visible
          await tester.pump(const Duration(milliseconds: 420));
          expect(controller.cameraProgress, closeTo(1.0, 0.01));
          expect(controller.glowIntensity, closeTo(1.0, 0.02));
          expect(controller.hudAxisWidthFactor, greaterThan(0.3));

          // At 580ms: HUD expanding via ClipRect + Align(heightFactor), organ dimming 100% -> 35%
          await tester.pump(const Duration(milliseconds: 160));
          expect(controller.hudSheetHeightFactor, greaterThan(0.3));
          expect(controller.hudSheetHeightFactor, lessThan(1.0));
          expect(controller.glowIntensity, lessThan(0.9));
          expect(controller.glowIntensity, greaterThan(0.35));

          // Verify expansion uses ClipRect + Align(heightFactor) with zero scaleY distortion on text
          expect(find.byKey(const Key('clinical_hud_clip_rect')), findsOneWidget);
          final Align heightAlign = tester.widget<Align>(
            find.byKey(const Key('clinical_hud_height_align')),
          );
          expect(heightAlign.heightFactor, greaterThan(0.3));
          expect(heightAlign.heightFactor, lessThan(1.0));
          final ancestorTransforms = tester.widgetList<Transform>(
            find.ancestor(
              of: find.byKey(const Key('clinical_hud_conclusion_text')),
              matching: find.byType(Transform),
            ),
          );
          for (final t in ancestorTransforms) {
            expect(t.transform.storage[5], closeTo(1.0, 1e-6));
          }

          // Complete 720ms choreography
          await tester.pump(const Duration(milliseconds: 160));
          expect(controller.phase, HealthDashboardFocusPhase.focused);
          expect(controller.glowIntensity, closeTo(0.35, 0.01));
          expect(controller.hudSheetHeightFactor, closeTo(1.0, 0.01));
          expect(controller.hudContentOpacity, closeTo(1.0, 0.01));

          // Verify status badge, system title, and exact Neon conclusion / noData fallback
          expect(find.byKey(const Key('clinical_system_hud')), findsOneWidget);
          expect(
            tester
                .widget<Text>(find.byKey(const Key('clinical_hud_status_badge')))
                .data,
            expectedData.status.badgeLabel,
          );
          expect(
            tester
                .widget<Text>(find.byKey(const Key('clinical_hud_system_title')))
                .data,
            config.id.displayName,
          );
          expect(
            tester
                .widget<Text>(
                  find.byKey(const Key('clinical_hud_conclusion_text')),
                )
                .data,
            expectedData.effectiveConclusion,
          );

          // Verify OrganGlowPainter is actively held at 35% behind glass
          final CustomPaint glowSlot = tester.widget<CustomPaint>(
            find.byKey(const Key('health_dashboard_organ_glow_slot')),
          );
          final OrganGlowPainter painter =
              glowSlot.painter! as OrganGlowPainter;
          expect(painter.activeSystem, config.id);
          expect(painter.glowIntensity, closeTo(0.35, 0.01));

          // Close via × button (44x44 target) on even indices, outside scrim on odd indices
          if (config.id.index.isEven) {
            final Rect closeRect = tester.getRect(
              find.byKey(const Key('clinical_hud_close_button')),
            );
            expect(closeRect.width, greaterThanOrEqualTo(44.0));
            expect(closeRect.height, greaterThanOrEqualTo(44.0));
            await tester.tap(find.byKey(const Key('clinical_hud_close_button')));
          } else {
            await tester.tapAt(const Offset(206.0, 40.0));
          }
          await tester.pump();
          expect(controller.phase, HealthDashboardFocusPhase.returning);

          // Mid-close (220ms): content faded, sheet collapsing smoothly via easeInCubic, glow dimming < 0.35
          await tester.pump(const Duration(milliseconds: 220));
          expect(controller.hudContentOpacity, closeTo(0.0, 0.01));
          expect(controller.hudSheetHeightFactor, greaterThan(0.1));
          expect(controller.hudSheetHeightFactor, lessThan(0.85));
          expect(controller.glowIntensity, lessThan(0.25));

          // Complete 440ms return
          await tester.pump(const Duration(milliseconds: 260));
          expect(controller.phase, HealthDashboardFocusPhase.idle);
          expect(controller.selectedSystem, isNull);
          expect(controller.glowIntensity, 0.0);
          expect(controller.overlayOpacity, 1.0);
          expect(find.byKey(const Key('clinical_system_hud')), findsNothing);
          final Transform returnedTransform = tester.widget<Transform>(
            find.byKey(const Key('health_dashboard_camera_transform')),
          );
          expect(returnedTransform.transform, Matrix4.identity());
        }
      },
    );

    testWidgets(
      'long Neon conclusion scrolls smoothly inside 60% maxHeight HUD without overflow and ignores rapid duplicate taps',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        final controller = HealthDashboardFocusController(vsync: tester);
        addTearDown(controller.dispose);

        final String longText = List<String>.generate(
          28,
          (i) =>
              'Paragraph ${i + 1}: Your cardiovascular markers remain well balanced with steady resting pulse recovery and healthy vascular responsiveness.',
        ).join('\n\n');

        final customData = <OrganSystemId, OrganSystemDashboardData>{
          for (final id in OrganSystemId.values)
            id: OrganSystemDashboardData(
              systemId: id,
              status: id == OrganSystemId.cardiovascular
                  ? SystemStatus.attention
                  : SystemStatus.noData,
              conclusion: id == OrganSystemId.cardiovascular ? longText : null,
            ),
        };

        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: HealthDashboardView(
                systemStatuses: <OrganSystemId, SystemStatus>{
                  for (final e in customData.entries) e.key: e.value.status,
                },
                systemData: customData,
                focusController: controller,
              ),
            ),
          ),
        );
        await tester.pump();

        // Tap cardiovascular and spam rapid duplicate taps mid-opening
        await tester.tap(
          find.byKey(const Key('dashboard_capsule_cardiovascular')),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 120));
        await controller.focusSystem(OrganSystemId.renal);
        await controller.returnToIdle();
        await tester.pump(const Duration(milliseconds: 640));

        expect(tester.takeException(), isNull);
        expect(controller.phase, HealthDashboardFocusPhase.focused);
        expect(controller.selectedSystem, OrganSystemId.cardiovascular);

        // Verify HUD dimensions: width == viewportWidth - 32, height <= 60% viewportHeight
        final Rect hudRect = tester.getRect(
          find.byKey(const Key('clinical_system_hud')),
        );
        expect(hudRect.width, closeTo(412.0 - 32.0, 0.5));
        expect(hudRect.height, lessThanOrEqualTo(915.0 * 0.60 + 0.5));

        // Verify scrolling works cleanly
        final ScrollableState scrollable = tester.state<ScrollableState>(
          find.descendant(
            of: find.byKey(const Key('clinical_hud_scroll_view')),
            matching: find.byType(Scrollable),
          ),
        );
        expect(scrollable.position.maxScrollExtent, greaterThan(100.0));
        await tester.drag(
          find.byKey(const Key('clinical_hud_scroll_view')),
          const Offset(0.0, -300.0),
        );
        await tester.pumpAndSettle();
        expect(scrollable.position.pixels, greaterThan(50.0));
        expect(tester.takeException(), isNull);

        // Back button closes HUD without popping route
        final dynamic widgetsAppState = tester.state(find.byType(WidgetsApp));
        await widgetsAppState.didPopRoute();
        await tester.pump();
        expect(controller.phase, HealthDashboardFocusPhase.returning);
        await tester.pump(const Duration(milliseconds: 480));
        expect(controller.phase, HealthDashboardFocusPhase.idle);
        expect(find.byType(HealthDashboardView), findsOneWidget);
      },
    );

    test(
      'cycle-fenced resolver never mixes INITIAL and NEO reports and fails closed to noData',
      () {
        final initialReports = _buildSampleReports(
          cycleId: 'cycle_init_1',
          statuses: const <OrganSystemId, SystemStatus>{
            OrganSystemId.cardiovascular: SystemStatus.priority,
            OrganSystemId.renal: SystemStatus.noData,
          },
          textPrefix: 'INITIAL',
        );
        final neoReports = _buildSampleReports(
          cycleId: 'cycle_neo_2',
          statuses: const <OrganSystemId, SystemStatus>{
            OrganSystemId.cardiovascular: SystemStatus.optimal,
            OrganSystemId.renal: SystemStatus.attention,
          },
          textPrefix: 'NEO',
        );

        // Mix stale INITIAL cardiovascular with active NEO cycle_id
        final mixed = <String, ClientModelReportResponse>{
          'cvs': initialReports['cvs']!,
          'kidneys': neoReports['kidneys']!,
        };

        final resolved = resolveDashboardSystemDataFromReports(
          cachedSystemReports: mixed,
          activeCycleId: 'cycle_neo_2',
        );

        // Stale INITIAL report is ignored -> fails closed to noData + placeholder
        expect(resolved[OrganSystemId.cardiovascular]!.status, SystemStatus.noData);
        expect(
          resolved[OrganSystemId.cardiovascular]!.effectiveConclusion,
          kNoDataConclusionPlaceholder,
        );

        // Matching NEO report resolves cleanly
        expect(resolved[OrganSystemId.renal]!.status, SystemStatus.attention);
        expect(resolved[OrganSystemId.renal]!.conclusion, contains('NEO'));
        expect(resolved[OrganSystemId.renal]!.cycleId, 'cycle_neo_2');
        expect(resolved[OrganSystemId.renal]!.reportVersion, 2);
      },
    );
  });
}
