import 'package:aegis_health/models/health_dashboard_models.dart';
import 'package:aegis_health/widgets/health_dashboard_scene.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

bool _segmentsIntersect(Offset p1, Offset p2, Offset q1, Offset q2) {
  double cross(Offset a, Offset b, Offset c) =>
      (b.dx - a.dx) * (c.dy - a.dy) - (b.dy - a.dy) * (c.dx - a.dx);

  final d1 = cross(q1, q2, p1);
  final d2 = cross(q1, q2, p2);
  final d3 = cross(p1, p2, q1);
  final d4 = cross(p1, p2, q2);

  if (((d1 > 0 && d2 < 0) || (d1 < 0 && d2 > 0)) &&
      ((d3 > 0 && d4 < 0) || (d3 < 0 && d4 > 0))) {
    return true;
  }
  return false;
}

bool _polylinesIntersect(List<Offset> a, List<Offset> b) {
  for (int i = 0; i < a.length - 1; i++) {
    for (int j = 0; j < b.length - 1; j++) {
      if (_segmentsIntersect(a[i], a[i + 1], b[j], b[j + 1])) {
        return true;
      }
    }
  }
  return false;
}

bool _segmentIntersectsRect(Offset p1, Offset p2, Rect rect) {
  if (rect.contains(p1) || rect.contains(p2)) return true;
  final topLeft = rect.topLeft;
  final topRight = rect.topRight;
  final bottomLeft = rect.bottomLeft;
  final bottomRight = rect.bottomRight;
  return _segmentsIntersect(p1, p2, topLeft, topRight) ||
      _segmentsIntersect(p1, p2, topRight, bottomRight) ||
      _segmentsIntersect(p1, p2, bottomRight, bottomLeft) ||
      _segmentsIntersect(p1, p2, bottomLeft, topLeft);
}

void main() {
  group('C4-G.1 Static Health Dashboard', () {
    testWidgets(
      'renders all 8 single-line system capsules, exact silhouette aspect ratio, top/bottom bars with no robot icon, and zero overflow on S24+',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        await tester.pumpWidget(
          const MaterialApp(
            debugShowCheckedModeBanner: false,
            home: Scaffold(
              backgroundColor: HealthDashboardPalette.bgPrimary,
              body: HealthDashboardView(
                systemStatuses: kDebugMockDashboardStatuses,
              ),
            ),
          ),
        );
        await tester.pump();

        expect(tester.takeException(), isNull);

        // 1. Single anatomical base asset with exact AspectRatio & BoxFit.contain
        final Image anatomyImage = tester.widget<Image>(
          find.byKey(const Key('health_dashboard_anatomy_image')),
        );
        expect(anatomyImage.fit, BoxFit.contain);
        expect(
          (anatomyImage.image as AssetImage).assetName,
          kAnatomyBaseAssetPath,
        );

        final AspectRatio stageAspect = tester.widget<AspectRatio>(
          find.descendant(
            of: find.byKey(const Key('health_dashboard_anatomy_stage')),
            matching: find.byType(AspectRatio),
          ),
        );
        expect(
          stageAspect.aspectRatio,
          closeTo(kAnatomyBaseAspectRatio, 1e-6),
        );

        // No procedural organ glow active in C4-G.1 idle state
        expect(
          find.byKey(const Key('health_dashboard_organ_glow_slot')),
          findsNothing,
        );

        // 2. All 8 system capsules present, ordered, single-line
        const expectedLeft = <String>[
          'NERVOUS',
          'RESPIRATORY',
          'GI TRACT',
          'IMMUNE & BLOOD',
        ];
        const expectedRight = <String>[
          'ENDOCRINE',
          'CARDIOVASCULAR',
          'RENAL',
          'MUSCULOSKELETAL',
        ];

        double prevLeftY = -1;
        for (final label in expectedLeft) {
          final finder = find.text(label);
          expect(finder, findsOneWidget);
          final textWidget = tester.widget<Text>(finder);
          expect(textWidget.maxLines, 1);
          expect(textWidget.softWrap, isFalse);
          final center = tester.getCenter(finder);
          expect(center.dx, lessThan(412 / 2));
          expect(center.dy, greaterThan(prevLeftY));
          prevLeftY = center.dy;
        }

        double prevRightY = -1;
        for (final label in expectedRight) {
          final finder = find.text(label);
          expect(finder, findsOneWidget);
          final textWidget = tester.widget<Text>(finder);
          expect(textWidget.maxLines, 1);
          expect(textWidget.softWrap, isFalse);
          final center = tester.getCenter(finder);
          expect(center.dx, greaterThan(412 / 2));
          expect(center.dy, greaterThan(prevRightY));
          prevRightY = center.dy;
        }

        // 3. Top bar & bottom bar (honest default watch status when disconnected; no robot icon on ATHENA)
        expect(find.text('SMART WATCH  •  OFFLINE'), findsOneWidget);
        expect(find.byKey(const Key('atlas_time_oval')), findsOneWidget);
        expect(find.text('Uploads'), findsOneWidget);
        expect(find.text('ATHENA'), findsOneWidget);
        expect(find.text('CURATOR CHAT'), findsNothing);
        expect(find.text('Summary'), findsOneWidget);

        expect(
          find.descendant(
            of: find.byKey(const Key('atlas_curator_chat_button')),
            matching: find.byType(Icon),
          ),
          findsNothing,
        );
      },
    );

    test(
      'geometry has zero capsule overlaps, zero leader-line intersections, and zero line-capsule collisions across S24+, compact, and short viewports',
      () {
        const testSizes = <Size>[
          Size(412, 915), // Samsung Galaxy S24+ logical
          Size(384, 832), // S24+ default zoom
          Size(360, 740), // Compact Android phone
          Size(412, 738), // 9:16 reference aspect
          Size(800, 600), // Short landscape/test viewport
        ];

        for (final size in testSizes) {
          final geometry = HealthDashboardLayoutGeometry.compute(
            viewportSize: size,
            textDirection: TextDirection.ltr,
          );

          // Silhouette rect matches exact natural aspect ratio and stays inside viewport
          expect(
            geometry.sceneRect.width / geometry.sceneRect.height,
            closeTo(kAnatomyBaseAspectRatio, 1e-4),
            reason: 'Aspect ratio mismatch on $size',
          );
          expect(geometry.sceneRect.left, greaterThanOrEqualTo(-0.01));
          expect(geometry.sceneRect.right, lessThanOrEqualTo(size.width + 0.01));

          // Capsules do not overlap each other and stay within viewport horizontally
          final ids = kOrganSystemConfigs.map((c) => c.id).toList();
          for (int i = 0; i < ids.length; i++) {
            final rectA = geometry.capsuleRects[ids[i]]!;
            expect(rectA.left, greaterThanOrEqualTo(0));
            expect(rectA.right, lessThanOrEqualTo(size.width));
            for (int j = i + 1; j < ids.length; j++) {
              final rectB = geometry.capsuleRects[ids[j]]!;
              expect(
                rectA.overlaps(rectB),
                isFalse,
                reason: 'Capsules ${ids[i]} and ${ids[j]} overlap on $size',
              );
            }
          }

          // Leader lines never cross each other and never pierce any capsule
          for (int i = 0; i < ids.length; i++) {
            final lineA = geometry.leaderLines[ids[i]]!;
            for (int j = i + 1; j < ids.length; j++) {
              final lineB = geometry.leaderLines[ids[j]]!;
              expect(
                _polylinesIntersect(lineA.points, lineB.points),
                isFalse,
                reason:
                    'Leader lines ${ids[i]} and ${ids[j]} intersect on $size',
              );
            }
            for (int k = 0; k < ids.length; k++) {
              final capsuleRect = geometry.capsuleRects[ids[k]]!;
              for (int seg = 0; seg < lineA.points.length - 1; seg++) {
                expect(
                  _segmentIntersectsRect(
                    lineA.points[seg],
                    lineA.points[seg + 1],
                    capsuleRect,
                  ),
                  isFalse,
                  reason:
                      'Leader line ${ids[i]} intersects capsule ${ids[k]} on $size',
                );
              }
            }
          }
        }
      },
    );

    testWidgets(
      'transformable anatomical stage is structurally isolated from fixed capsules & navigation bars',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        await tester.pumpWidget(
          const MaterialApp(
            home: Scaffold(
              body: HealthDashboardView(
                systemStatuses: kDebugMockDashboardStatuses,
              ),
            ),
          ),
        );
        await tester.pump();

        final Rect nervousRectIdentity = tester.getRect(
          find.byKey(const Key('dashboard_capsule_nervous')),
        );
        final Rect chatRectIdentity = tester.getRect(
          find.byKey(const Key('atlas_curator_chat_button')),
        );

        // Apply a future C4-G.2 camera zoom Matrix4 to the anatomical stage only
        final Matrix4 zoomMatrix = Matrix4.identity()
          ..translateByDouble(-100.0, -80.0, 0.0, 1.0)
          ..scaleByDouble(1.75, 1.75, 1.0, 1.0);

        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: HealthDashboardView(
                systemStatuses: kDebugMockDashboardStatuses,
                cameraTransform: zoomMatrix,
              ),
            ),
          ),
        );
        await tester.pump();

        // Capsules and bottom bar must remain 100% fixed in screen coordinates
        expect(
          tester.getRect(find.byKey(const Key('dashboard_capsule_nervous'))),
          nervousRectIdentity,
        );
        expect(
          tester.getRect(find.byKey(const Key('atlas_curator_chat_button'))),
          chatRectIdentity,
        );
      },
    );

    testWidgets(
      'preserves existing bottom & top bar action callbacks',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        int watchTaps = 0;
        int timeTaps = 0;
        int uploadsTaps = 0;
        int chatTaps = 0;
        int summaryTaps = 0;

        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: HealthDashboardView(
                systemStatuses: resolveDashboardSystemStatusesFromReports(
                  const {},
                ),
                onSmartWatchTap: () => watchTaps++,
                onTimeTap: () => timeTaps++,
                onUploadsTap: () => uploadsTaps++,
                onCuratorChatTap: () => chatTaps++,
                onSummaryTap: () => summaryTaps++,
              ),
            ),
          ),
        );
        await tester.pump();

        await tester.tap(find.byKey(const Key('dashboard_smart_watch_pill')));
        await tester.tap(find.byKey(const Key('atlas_time_oval')));
        await tester.tap(find.byKey(const Key('anamnesis_vault_fab')));
        await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
        await tester.tap(find.byKey(const Key('cascade_vault_fab')));
        await tester.pump();

        expect(watchTaps, 1);
        expect(timeTaps, 1);
        expect(uploadsTaps, 1);
        expect(chatTaps, 1);
        expect(summaryTaps, 1);
      },
    );

    test(
      'production status resolver defaults all 8 systems to noData when backend clinical statuses are absent',
      () {
        final resolved = resolveDashboardSystemStatusesFromReports(const {});
        expect(resolved.length, 8);
        for (final id in OrganSystemId.values) {
          expect(resolved[id], SystemStatus.noData);
        }

        // Debug mock covers all 4 clinical status enum values deterministically
        expect(
          kDebugMockDashboardStatuses.values.toSet(),
          containsAll(<SystemStatus>{
            SystemStatus.optimal,
            SystemStatus.attention,
            SystemStatus.priority,
            SystemStatus.noData,
          }),
        );
      },
    );
  });
}
