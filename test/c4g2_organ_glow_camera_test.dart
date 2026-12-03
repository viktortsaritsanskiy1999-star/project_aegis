import 'package:aegis_health/models/health_dashboard_models.dart';
import 'package:aegis_health/widgets/health_dashboard_focus_controller.dart';
import 'package:aegis_health/widgets/health_dashboard_scene.dart';
import 'package:aegis_health/widgets/organ_glow_painter.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  group('C4-G.2 Procedural Organ Glow & Camera System', () {
    testWidgets(
      'all 8 organ capsules trigger exact camera zoom + procedural glow (including noData systems) and return cleanly to identity',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        final controller = HealthDashboardFocusController(
          vsync: tester,
          enableHudChoreography: false,
        );
        addTearDown(controller.dispose);

        // Use production noData statuses to verify tapping works even with noData
        final noDataStatuses = resolveDashboardSystemStatusesFromReports(
          const {},
        );

        await tester.pumpWidget(
          MaterialApp(
            debugShowCheckedModeBanner: false,
            home: Scaffold(
              backgroundColor: HealthDashboardPalette.bgPrimary,
              body: HealthDashboardView(
                systemStatuses: noDataStatuses,
                focusController: controller,
              ),
            ),
          ),
        );
        await tester.pump();

        expect(controller.phase, HealthDashboardFocusPhase.idle);
        expect(controller.glowIntensity, 0.0);
        expect(
          find.byKey(const Key('health_dashboard_organ_glow_slot')),
          findsNothing,
        );

        for (final config in kOrganSystemConfigs) {
          final Rect capsuleRectBefore = tester.getRect(
            find.byKey(Key('dashboard_capsule_${config.id.canonicalId}')),
          );

          // Tap capsule
          await tester.tap(
            find.byKey(Key('dashboard_capsule_${config.id.canonicalId}')),
          );
          await tester.pump();

          expect(controller.phase, HealthDashboardFocusPhase.focusing);
          expect(controller.selectedSystem, config.id);

          // Mid-animation (180ms): overlay already faded out, glow rising, camera mid-way
          await tester.pump(const Duration(milliseconds: 180));
          expect(controller.overlayOpacity, lessThan(0.05));
          expect(controller.glowIntensity, greaterThan(0.3));
          expect(controller.glowIntensity, lessThan(1.0));

          final Transform midTransform = tester.widget<Transform>(
            find.byKey(const Key('health_dashboard_camera_transform')),
          );
          final double midScale = midTransform.transform.storage[0];
          expect(midScale, greaterThan(1.0));
          expect(midScale, lessThan(config.cameraZoomScale));

          // Complete 420ms focus animation
          await tester.pump(const Duration(milliseconds: 260));
          expect(controller.phase, HealthDashboardFocusPhase.focused);
          expect(controller.glowIntensity, closeTo(1.0, 0.01));
          expect(controller.overlayOpacity, closeTo(0.0, 0.01));

          // Verify exact target scale on Transform and active OrganGlowPainter
          final Transform focusedTransform = tester.widget<Transform>(
            find.byKey(const Key('health_dashboard_camera_transform')),
          );
          expect(
            focusedTransform.transform.storage[0],
            closeTo(config.cameraZoomScale, 0.01),
          );

          final CustomPaint glowSlot = tester.widget<CustomPaint>(
            find.byKey(const Key('health_dashboard_organ_glow_slot')),
          );
          final OrganGlowPainter painter =
              glowSlot.painter! as OrganGlowPainter;
          expect(painter.activeSystem, config.id);
          expect(painter.glowIntensity, closeTo(1.0, 0.01));

          // Fixed capsules must NOT move or scale during camera zoom
          expect(
            tester.getRect(
              find.byKey(Key('dashboard_capsule_${config.id.canonicalId}')),
            ),
            capsuleRectBefore,
          );

          // Return via temporary tap on free screen surface
          await tester.tap(
            find.byKey(const Key('health_dashboard_focus_dismiss_surface')),
          );
          await tester.pump();
          expect(controller.phase, HealthDashboardFocusPhase.returning);

          // Mid-return (220ms): smoothly pulling back, glow dimming
          await tester.pump(const Duration(milliseconds: 220));
          expect(controller.glowIntensity, lessThan(0.8));
          expect(controller.glowIntensity, greaterThan(0.05));

          // Complete 440ms return
          await tester.pump(const Duration(milliseconds: 260));
          expect(controller.phase, HealthDashboardFocusPhase.idle);
          expect(controller.selectedSystem, isNull);
          expect(controller.glowIntensity, 0.0);
          expect(controller.overlayOpacity, 1.0);

          final Transform returnedTransform = tester.widget<Transform>(
            find.byKey(const Key('health_dashboard_camera_transform')),
          );
          expect(returnedTransform.transform, Matrix4.identity());
          expect(
            find.byKey(const Key('health_dashboard_organ_glow_slot')),
            findsNothing,
          );
        }
      },
    );

    testWidgets(
      'blocks rapid duplicate taps during focusing and returning transitions without corrupting state',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        final controller = HealthDashboardFocusController(
          vsync: tester,
          enableHudChoreography: false,
        );
        addTearDown(controller.dispose);

        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: HealthDashboardView(
                systemStatuses: kDebugMockDashboardStatuses,
                focusController: controller,
              ),
            ),
          ),
        );
        await tester.pump();

        // Tap cardiovascular
        await tester.tap(
          find.byKey(const Key('dashboard_capsule_cardiovascular')),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 60));
        expect(controller.phase, HealthDashboardFocusPhase.focusing);
        expect(controller.selectedSystem, OrganSystemId.cardiovascular);

        // Rapidly attempt to focus another organ mid-transition (both programmatically and via tap)
        await controller.focusSystem(OrganSystemId.nervous);
        await controller.returnToIdle();
        await tester.tap(
          find.byKey(const Key('dashboard_capsule_nervous')),
          warnIfMissed: false,
        );
        await tester.pump(const Duration(milliseconds: 400));

        // Still cleanly focused on cardiovascular
        expect(controller.phase, HealthDashboardFocusPhase.focused);
        expect(controller.selectedSystem, OrganSystemId.cardiovascular);

        // Trigger return and spam taps during return
        await tester.tap(
          find.byKey(const Key('health_dashboard_focus_dismiss_surface')),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));
        expect(controller.phase, HealthDashboardFocusPhase.returning);

        await controller.focusSystem(OrganSystemId.renal);
        await controller.returnToIdle();
        await tester.pump(const Duration(milliseconds: 380));

        // Cleanly back in idle
        expect(controller.phase, HealthDashboardFocusPhase.idle);
        expect(controller.selectedSystem, isNull);
        expect(controller.glowIntensity, 0.0);
      },
    );

    testWidgets(
      'system Back navigation (PopScope) returns from focused state to idle instead of popping route',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        final controller = HealthDashboardFocusController(
          vsync: tester,
          enableHudChoreography: false,
        );
        addTearDown(controller.dispose);

        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: HealthDashboardView(
                systemStatuses: kDebugMockDashboardStatuses,
                focusController: controller,
              ),
            ),
          ),
        );
        await tester.pump();

        await tester.tap(find.byKey(const Key('dashboard_capsule_nervous')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 460));
        expect(controller.phase, HealthDashboardFocusPhase.focused);

        // Simulate system Back button press
        final dynamic widgetsAppState = tester.state(find.byType(WidgetsApp));
        await widgetsAppState.didPopRoute();
        await tester.pump();

        expect(controller.phase, HealthDashboardFocusPhase.returning);
        await tester.pump(const Duration(milliseconds: 460));
        expect(controller.phase, HealthDashboardFocusPhase.idle);
        expect(find.byType(HealthDashboardView), findsOneWidget);
      },
    );

    testWidgets(
      'prepared C4-G.3 HUD dimming hook adjusts glowIntensity to 0.35 without moving camera',
      (WidgetTester tester) async {
        final controller = HealthDashboardFocusController(
          vsync: tester,
          enableHudChoreography: false,
        );
        addTearDown(controller.dispose);

        final geometry = HealthDashboardLayoutGeometry.compute(
          viewportSize: const Size(412, 915),
          textDirection: TextDirection.ltr,
        );

        controller.focusSystem(OrganSystemId.cardiovascular);
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 450));
        expect(controller.phase, HealthDashboardFocusPhase.focused);

        final Matrix4 matrixBefore = controller.computeCameraMatrix(geometry);
        expect(controller.glowIntensity, closeTo(1.0, 0.01));

        // Simulate C4-G.3 HUD sheet opening -> dim organ glow to 35%
        controller.setHudGlowMultiplier(0.35);
        expect(controller.glowIntensity, closeTo(0.35, 0.01));
        expect(controller.computeCameraMatrix(geometry), matrixBefore);
      },
    );
  });
}
