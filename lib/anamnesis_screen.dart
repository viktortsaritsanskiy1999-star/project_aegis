import 'dart:async';
import 'dart:math' as math;
import 'dart:ui';
import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter/services.dart';
import 'package:provider/provider.dart';
import 'services/api/aegis_api_client.dart';
import 'services/auth/auth_session_manager.dart';
import 'services/vault_service.dart';
import 'widgets/aegis_device_pairing_modal.dart';
import 'widgets/aegis_shutters.dart';
import 'widgets/anamnesis_error_banner.dart';
import 'widgets/anamnesis_obsidian_ui.dart';
import 'widgets/returning_cycle_banner.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';

class AnamnesisScreen extends StatefulWidget {
  final int? initialPage;
  final bool managedByRootGate;
  final VoidCallback? onM1Completed;

  const AnamnesisScreen({
    super.key,
    this.initialPage,
    this.managedByRootGate = false,
    this.onM1Completed,
  });

  @override
  _AnamnesisScreenState createState() => _AnamnesisScreenState();
}

class _AnamnesisScreenState extends State<AnamnesisScreen>
    with SingleTickerProviderStateMixin {
  late final PageController _controller;
  int _currentPage = 0;
  final int _totalPages = 17;

  // --- SELECTION STATES ---
  final Set<int> _ageGateSelectedCards = <int>{};
  String? _currentError; // Universal error indicator for the current screen
  int _errorSequence = 0;
  Timer? _errorDismissTimer;
  int _scrollSequence = 0;
  Timer? _scrollMidFlightTimer;
  Timer? _scrollSettleTimer;
  late final AnimationController _errorAnimationController;
  late final Animation<double> _errorOpacity;
  late final Animation<Offset> _errorSlide;
  String? _selectedGender;
  bool _isSmokingBranch = false;
  bool _isSmokingFrequencyBranch = false;
  bool _isAlcoholBranch = false;
  bool _isSubmitting = false;
  bool _hasNavigatedAfterSubmit = false;
  bool _isScreenDisposed = false;
  bool _hasCheckedPendingM1OnMount = false;
  bool _bannerDismissed = false;
  bool _hasShownReturningBannerOnCycle = false;
  bool _isKeepingPreviousAnamnesis = false;
  String? _lastSeenReturningCycleId;
  String? _m1RecoveryNoticeMessage;
  int? _lastSeenEpoch;
  String? _lastSeenPatientId;
  int? _lastSeenHydrationRevision;

  // --- STAGE 1 ENHANCED STATES ---
  // Card 1: Bio Profile
  final GlobalKey _bioGenderKey = GlobalKey();
  final GlobalKey _bioAgeKey = GlobalKey();
  final GlobalKey _bioPregnancyKey = GlobalKey();
  final GlobalKey _bioPregnancyTrimesterKey = GlobalKey();
  final GlobalKey _bioPregnancyWeeksKey = GlobalKey();
  final GlobalKey _bioBreastfeedingKey = GlobalKey();
  String? _bioGenderError;
  String? _bioAgeError;
  String? _bioPregnancyError;
  String? _bioPregnancyTrimesterError;
  String? _bioPregnancyWeeksError;
  String? _bioBreastfeedingError;
  bool _ageConfirmedUnusual = false;
  String? _pregnancyStatus;
  String? _pregnancyTrimester;
  final TextEditingController _pregnancyWeeksController = TextEditingController();
  String? _breastfeedingStatus;

  // Card 2: Dimensions & Dynamics
  final GlobalKey _dimHeightKey = GlobalKey();
  final GlobalKey _dimWeightKey = GlobalKey();
  final GlobalKey _dimWeightChangeStatusKey = GlobalKey();
  final GlobalKey _dimWeightChangeAmountKey = GlobalKey();
  final GlobalKey _dimWeightChangeIntentionalKey = GlobalKey();
  String? _dimHeightError;
  String? _dimWeightError;
  String? _dimWeightChangeStatusError;
  String? _dimWeightChangeAmountError;
  String? _dimWeightChangeIntentionalError;
  bool _heightConfirmedUnusual = false;
  bool _weightConfirmedUnusual = false;
  String? _weightChangeStatus;
  final TextEditingController _weightChangeAmountController = TextEditingController();
  String? _weightChangeIntentional;

  // Card 3: Nicotine
  final GlobalKey _nicProductsKey = GlobalKey();
  final Map<String, GlobalKey> _nicTenureKeys = {};
  final GlobalKey _nicFreqKey = GlobalKey();
  final GlobalKey _nicCigarettesPerDayKey = GlobalKey();
  final GlobalKey _nicQuitKey = GlobalKey();
  String? _nicProductsError;
  String? _nicTenureErrorProd;
  String? _nicTenureError;
  String? _nicFreqError;
  String? _nicCigarettesPerDayError;
  String? _nicQuitError;
  String? _nicotineStatus;
  final Set<String> _nicotineProducts = {};
  final Map<String, String> _nicotineProductTenure = {};
  String? _nicotineCurrentFrequency;
  final Map<String, dynamic> _nicotineQuantities = {};
  String? _nicotineQuitWhen;
  int _nicotineSubStep = 0;

  // Card 4: Alcohol
  final GlobalKey _alcTypesKey = GlobalKey();
  final Map<String, GlobalKey> _alcVolumeKeys = {};
  String? _alcTypesError;
  String? _alcVolumeErrorType;
  String? _alcVolumeError;
  String? _alcoholStatus;
  final Set<String> _alcoholTypes = {};
  final Map<String, String> _alcoholVolumes = {};
  final TextEditingController _alcoholCommentController = TextEditingController();
  int _alcoholSubStep = 0;

  // Card 5: Additional Health Factors (Substances)
  final GlobalKey _specTypesKey = GlobalKey();
  final GlobalKey _specLastUseKey = GlobalKey();
  String? _specTypesError;
  String? _specLastUseError;
  final Set<String> _substanceTypes = {};
  String? _substanceLastUse;
  final TextEditingController _substanceNotesController = TextEditingController();

  // --- STAGE 2 ENHANCED STATES ---
  // Card 6: Sleep & Recovery
  final GlobalKey _sleepDurationKey = GlobalKey();
  final GlobalKey _sleepQualityKey = GlobalKey();
  final GlobalKey _sleepSymptomsKey = GlobalKey();
  final GlobalKey _sleepScheduleKey = GlobalKey();
  String? _sleepDurationError;
  String? _sleepQualityError;
  String? _sleepSymptomsError;
  String? _sleepScheduleError;
  String? _sleepDuration;
  String? _sleepQuality;
  final Set<String> _selectedSleepSymptoms = {};
  String? _sleepSchedule;
  final TextEditingController _sleepNotesController = TextEditingController();

  // Card 7: Diet & Eating Habits (merged)
  final GlobalKey _dietTypeKey = GlobalKey();
  final GlobalKey _dietCustomKey = GlobalKey();
  final GlobalKey _dietExcludedKey = GlobalKey();
  final GlobalKey _dietExcludedHeaderKey = GlobalKey();
  final GlobalKey _dietMealsKey = GlobalKey();
  final GlobalKey _dietSnacksKey = GlobalKey();
  final GlobalKey _dietStaplesKey = GlobalKey();
  final GlobalKey _dietOccasionalKey = GlobalKey();
  final Map<String, GlobalKey> _dietOccasionalItemKeys = {};
  String? _dietTypeError;
  String? _dietCustomError;
  String? _dietExcludedError;
  String? _dietMealsError;
  String? _dietSnacksError;
  String? _dietStaplesError;
  String? _dietOccasionalError;
  String? _dietType;
  final TextEditingController _dietCustomDetailsController = TextEditingController();
  bool _hasExcludedFoods = false;
  bool _excludedFoodsCollapsed = false;
  final TextEditingController _excludedFoodsController = TextEditingController();
  String? _dietMealsPerDay;
  String? _dietSnacksPerDay;
  final Set<String> _dietStaples = {};
  final Set<String> _dietOccasionalFoods = {};
  final Map<String, String> _dietFoodFrequencies = {};
  String? _activeOccasionalFood;
  final TextEditingController _dietDayDescriptionController = TextEditingController();

  // Card 8: Drinks & Hydration
  final GlobalKey _drinksVolumeKey = GlobalKey();
  final GlobalKey _drinksTypesKey = GlobalKey();
  final GlobalKey _drinksCoffeeKey = GlobalKey();
  final GlobalKey _drinksCoffeeHeaderKey = GlobalKey();
  String? _drinksVolumeError;
  String? _drinksTypesError;
  String? _drinksCoffeeError;
  String? _drinksTotalVolume;
  final Set<String> _drinksTypes = {};
  bool _drinksCoffeeCollapsed = false;
  final Set<String> _drinksCoffeeTypes = {};
  String? _drinksCoffeeFrequency;
  String? _drinksCaffeineFrequency;
  final TextEditingController _drinksDayDescriptionController = TextEditingController();

  // --- STAGE 3 ENHANCED STATES ---
  // Card 9: Digestion & Gastrointestinal Health
  final GlobalKey _giSymptomsKey = GlobalKey();
  final Map<String, GlobalKey> _giSymptomItemKeys = {};
  String? _giSymptomsError;
  final Set<String> _giSymptoms = {};
  final Map<String, String> _giSymptomFrequencies = {};
  final Map<String, String> _giSymptomDurations = {};
  String? _activeGiSymptom;
  final TextEditingController _giDetailsController = TextEditingController();

  // Card 10: Work & Daily Routine
  final GlobalKey _workActivityKey = GlobalKey();
  final GlobalKey _workScheduleKey = GlobalKey();
  final GlobalKey _workStressKey = GlobalKey();
  String? _workActivityError;
  String? _workScheduleError;
  String? _workStressError;
  final TextEditingController _workOccupationController = TextEditingController();
  String? _workActivity;
  String? _workSchedule;
  String? _workStress;
  final TextEditingController _workNotesController = TextEditingController();

  // Card 11: Physical Activity
  final GlobalKey _sportLevelKey = GlobalKey();
  final GlobalKey _sportDaysKey = GlobalKey();
  final GlobalKey _sportDurationKey = GlobalKey();
  final GlobalKey _sportTypesKey = GlobalKey();
  final GlobalKey _sportOtherKey = GlobalKey();
  String? _sportLevelError;
  String? _sportDaysError;
  String? _sportDurationError;
  String? _sportTypesError;
  String? _sportOtherError;
  String? _sportLevel;
  String? _activityDaysPerWeek;
  String? _activityDurationMinutes;
  final Set<String> _activityTypes = {};
  final TextEditingController _activityOtherController = TextEditingController();
  final TextEditingController _activityNotesController = TextEditingController();

  // --- STAGE 4 ENHANCED STATES ---
  // Card 12: Chronic Conditions & Medical History
  final GlobalKey _chronicKey = GlobalKey();
  final Map<String, GlobalKey> _chronicCategoryItemKeys = {};
  String? _chronicError;
  final Set<String> _chronicCategories = {};
  final Map<String, Map<String, String>> _chronicConditionDetails = {};
  final Map<String, TextEditingController> _chronicDiagnosisControllers = {};
  final Map<String, TextEditingController> _chronicWhenControllers = {};
  final Map<String, TextEditingController> _chronicSymptomsControllers = {};
  String? _activeChronicCategory;
  final TextEditingController _chronicNotesController = TextEditingController();

  // Card 13: Recent Illnesses & Health Events
  final GlobalKey _recentKey = GlobalKey();
  final Map<String, GlobalKey> _recentEventItemKeys = {};
  String? _recentError;
  final Set<String> _recentEvents = {};
  final Map<String, Map<String, String>> _recentEventDetails = {};
  final Map<String, TextEditingController> _recentDetailsControllers = {};
  String? _activeRecentEvent;
  final TextEditingController _recentNotesController = TextEditingController();

  // Card 14: Infectious Disease History
  final GlobalKey _infectiousStatusKey = GlobalKey();
  final GlobalKey _infectiousDiagnosedKey = GlobalKey();
  String? _infectiousStatusError;
  String? _infectiousDiagnosedError;
  String? _infectiousHistoryStatus;
  final Set<String> _infectiousDiagnosed = {};
  final TextEditingController _infectiousDiagnosedNotesController = TextEditingController();
  final Set<String> _infectiousTestedNegative = {};
  final TextEditingController _infectiousLastTestedController = TextEditingController();

  // --- STAGE 5 ENHANCED STATES ---
  // Card 15: Family History & Heredity
  final GlobalKey _familyStatusKey = GlobalKey();
  final GlobalKey _familyRelativesKey = GlobalKey();
  final Map<String, GlobalKey> _familyRelativeItemKeys = {};
  String? _familyStatusError;
  String? _familyRelativesError;
  String? _familyHistoryStatus;
  final Set<String> _familyRelatives = {};
  final Map<String, Set<String>> _familyRelativeConditions = {};
  final Map<String, TextEditingController> _familyDetailsControllers = {};
  final TextEditingController _familyOtherRelController = TextEditingController();
  String? _activeFamilyRelative;

  // Card 16: Medications, Vitamins & Supplements
  final GlobalKey _medsStatusKey = GlobalKey();
  final GlobalKey _medsCategoriesKey = GlobalKey();
  final Map<String, GlobalKey> _medicationCategoryItemKeys = {};
  String? _medsStatusError;
  String? _medsCategoriesError;
  String? _medicationsStatus;
  final Set<String> _medicationCategories = {};
  final Map<String, TextEditingController> _medicationNameControllers = {};
  final Map<String, TextEditingController> _medicationCourseControllers = {};
  final Map<String, Map<String, String>> _medicationDraftArchive = {};
  String? _activeMedicationCategory;

  TextEditingController _getMapController(Map<String, TextEditingController> map, String key) {
    return map.putIfAbsent(key, () => TextEditingController());
  }

  String _clampSummary(String text, {int maxLen = 1000}) {
    if (text.length <= maxLen) return text;
    return '${text.substring(0, maxLen - 3)}...';
  }

  void _clearChronicCategoryControllers(String cat) {
    _chronicDiagnosisControllers[cat]?.clear();
    _chronicWhenControllers[cat]?.clear();
    _chronicSymptomsControllers[cat]?.clear();
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final vault = Provider.of<VaultService>(context, listen: true);
    final bool isInitialDependencies = _lastSeenEpoch == null;
    final String? activeNeoCycleId =
        vault.isNeoReassessment ? vault.consiliumCycleId?.trim() : null;
    final bool returningCycleChanged =
        _lastSeenReturningCycleId != activeNeoCycleId;
    final patientOrEpochChanged =
        _lastSeenPatientId != vault.activePatientId ||
        (_lastSeenEpoch != null && _lastSeenEpoch != vault.sessionEpoch) ||
        (!isInitialDependencies && returningCycleChanged);
    bool shouldCheckRestoredPage = false;
    if (patientOrEpochChanged) {
      _hasCheckedPendingM1OnMount = false;
      _m1RecoveryNoticeMessage = null;
      _bannerDismissed = !vault.isReturningCycleBannerEligible;
      _hasShownReturningBannerOnCycle = vault.isReturningCycleBannerEligible;
      _isKeepingPreviousAnamnesis = false;
      final int resetPage =
          isInitialDependencies ? (widget.initialPage ?? 0).clamp(0, _totalPages - 1) : (activeNeoCycleId != null ? 1 : 0);
      _resetLocalState(targetPage: resetPage);
      _restoreLocalStateFromVault(vault);
      shouldCheckRestoredPage = !isInitialDependencies || widget.initialPage == null;
    } else if (_lastSeenHydrationRevision == null ||
        _lastSeenHydrationRevision != vault.hydrationRevision) {
      _restoreLocalStateFromVault(vault);
      if (!vault.isReturningCycleBannerEligible) {
        _bannerDismissed = true;
      }
      shouldCheckRestoredPage = true;
    }
    _lastSeenReturningCycleId = activeNeoCycleId;
    if (!_hasCheckedPendingM1OnMount && vault.isPatientVaultReady) {
      _hasCheckedPendingM1OnMount = true;
      if (vault.hasPendingM1Submission) {
        final capturedPatientId = vault.activePatientId;
        final capturedEpoch = vault.sessionEpoch;
        WidgetsBinding.instance.addPostFrameCallback((_) {
          _checkPendingM1OnScreenResume(
            expectedPatientId: capturedPatientId,
            expectedEpoch: capturedEpoch,
          );
        });
      }
    }
    if (shouldCheckRestoredPage &&
        widget.managedByRootGate &&
        _currentPage == 0) {
      final global = vault.getSystemContext('global');
      if (global['age_confirmation'] == 'Confirmed') {
        final int? explicitLastPage =
            (global['anamnesis_last_page'] as num?)?.toInt();
        final int candidatePage = explicitLastPage ??
            (vault.draftConfirmedCard > 0 ? vault.draftConfirmedCard + 1 : 1);
        final int targetPage = candidatePage.clamp(1, _totalPages - 1);
        _currentPage = targetPage;
        if (_controller.hasClients) {
          _controller.jumpToPage(targetPage);
        } else {
          WidgetsBinding.instance.addPostFrameCallback((_) {
            if (mounted && _controller.hasClients && _currentPage == targetPage) {
              _controller.jumpToPage(targetPage);
            }
          });
        }
      }
    }
    _lastSeenPatientId = vault.activePatientId;
    _lastSeenEpoch = vault.sessionEpoch;
    _lastSeenHydrationRevision = vault.hydrationRevision;
  }

  @override
  void didUpdateWidget(covariant AnamnesisScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.managedByRootGate &&
        _currentPage == 0 &&
        widget.initialPage != null &&
        widget.initialPage! > 0) {
      final vault = context.read<VaultService>();
      final global = vault.getSystemContext('global');
      if (global['age_confirmation'] == 'Confirmed') {
        final int targetPage = widget.initialPage!.clamp(1, _totalPages - 1);
        _currentPage = targetPage;
        if (_controller.hasClients) {
          _controller.jumpToPage(targetPage);
        } else {
          WidgetsBinding.instance.addPostFrameCallback((_) {
            if (mounted && _controller.hasClients && _currentPage == targetPage) {
              _controller.jumpToPage(targetPage);
            }
          });
        }
      }
    }
  }

  static const Map<String, String> _legacyNicotineProductMap = {
    'Обычные сигареты': 'Conventional cigarettes',
    'Вейп / электронные сигареты': 'E-cigarettes / vape',
    'Нагреваемый табак (IQOS и аналоги)': 'Heated tobacco (IQOS, etc.)',
    'Кальян': 'Waterpipe / hookah',
    'Другие ингаляционные продукты': 'Other inhaled nicotine products',
  };

  static const Map<String, String> _legacyNicotineTenureMap = {
    'Менее 1 года': 'Less than 1 year',
    '1–3 года': '1–3 years',
    '3–5 лет': '3–5 years',
    '5–10 лет': '5–10 years',
    'Более 10 лет': 'More than 10 years',
  };

  static const List<String> _occasionalNicotineFreqOptions = [
    'Less than 1 day a month',
    '1–3 days a month',
    '1–4 days a week',
  ];

  static const List<String> _regularNicotineFreqOptions = [
    '4–6 days a week',
    'Daily',
  ];

  static const Map<String, String> _legacyNicotineFreqMap = {
    'Реже 1 дня в месяц': 'Less than 1 day a month',
    '1–3 дня в месяц': '1–3 days a month',
    '1–3 дня в неделю': '1–4 days a week',
    '1–3 days a week': '1–4 days a week',
    '4–6 дней в неделю': '4–6 days a week',
    'Ежедневно': 'Daily',
  };

  static const Map<String, String> _legacyNicotineQuitMap = {
    'Менее 1 месяца назад': 'Less than 1 month ago',
    '1–6 месяцев назад': '1–6 months ago',
    '6–12 месяцев назад': '6–12 months ago',
    '1–5 лет назад': '1–5 years ago',
    'Более 5 лет назад': 'More than 5 years ago',
  };

  static const Map<String, String> _legacyVapeTypeMap = {
    'Солевой никотин': 'Salt nicotine',
    'Щелочной никотин': 'Freebase nicotine',
    'Без никотина': 'Nicotine-free',
    'Не знаю': 'Not sure',
  };

  static const Map<String, String> _legacyAlcoholTypeMap = {
    'Пиво': 'Beer',
    'Вино': 'Wine',
    'Игристое вино / шампанское': 'Sparkling wine / Champagne',
    'Коктейли, сидр': 'Cocktails / Cider',
    'Алкогольные энергетики': 'Alcoholic energy drinks',
    'Крепкие напитки (40% и выше)': 'Strong spirits (40%+)',
    'Крепкие напитки до 40%': 'Spirits (<40%)',
    'Другое': 'Other',
  };

  static const Map<String, String> _legacyAlcoholVolMap = {
    '0.33 л': '0.33 L',
    '0.5 л': '0.5 L',
    '1 л': '1 L',
    '1.5 л+': '1.5 L+',
    '150 мл (бокал)': '150 ml (glass)',
    '300 мл': '300 ml',
    '750 мл (бутылка)': '750 ml (bottle)',
    '200 мл': '200 ml',
    '400 мл': '400 ml',
    '600 мл+': '600 ml+',
    '250 мл': '250 ml',
    '500 мл': '500 ml',
    '1 л+': '1 L+',
    '50 мл (шот)': '50 ml (shot)',
    '100 мл': '100 ml',
    '500 мл+': '500 ml+',
  };

  static const Map<String, String> _legacySubstanceTypeMap = {
    'Каннабис / марихуана': 'Cannabis / Marijuana',
    'Стимулирующие вещества': 'Stimulants',
    'Седативные вещества без назначения врача': 'Non-prescribed sedatives',
    'Опиоиды без назначения врача': 'Non-prescribed opioids',
    'Другие психоактивные вещества': 'Other psychoactive substances',
    'Употреблял(а) ранее, сейчас нет': 'Used in the past, not currently',
    'Не употребляю': 'None',
    'Предпочитаю не отвечать': 'Prefer not to say',
  };

  static const Map<String, String> _legacySubstanceLastUseMap = {
    'Менее 7 дней назад': 'Less than 7 days ago',
    'От 7 дней до 1 месяца назад': '7 days to 1 month ago',
    'Более 1 месяца назад': 'More than 1 month ago',
    'Не хочу уточнять': 'Prefer not to say',
  };

  void _restoreLocalStateFromVault(VaultService vault) {
    final global = vault.getSystemContext('global');
    if (global.isEmpty) return;
    if (_selectedGender == null && global['gender'] != null) {
      final g = global['gender'].toString().trim().toLowerCase();
      if (g == 'male' || g == 'm' || g == 'мужской' || g == 'м') {
        _selectedGender = 'm';
      }
      if (g == 'female' || g == 'f' || g == 'женский' || g == 'ж') {
        _selectedGender = 'f';
      }
    }
    if (_customInputController.text.isEmpty && global['age'] != null) {
      _customInputController.text = global['age'].toString();
    }
    if (global['age_confirmed_unusual'] == true) {
      _ageConfirmedUnusual = true;
    }
    if (_pregnancyStatus == null && global['pregnancy_status'] != null) {
      final p = global['pregnancy_status'].toString().trim();
      final pLower = p.toLowerCase();
      if (pLower == 'да' || pLower == 'yes') {
        _pregnancyStatus = 'Yes';
      } else if (pLower == 'возможно, но не подтверждено' ||
          pLower == 'possible' ||
          pLower == 'possible_unconfirmed' ||
          pLower == 'possibly, but not confirmed') {
        _pregnancyStatus = 'possible';
      } else if (pLower == 'нет' || pLower == 'no') {
        _pregnancyStatus = 'No';
      } else if (pLower == 'предпочитаю не отвечать' ||
          pLower == 'prefer_not_to_say' ||
          pLower == 'prefer not to say' ||
          pLower == 'prefer not to answer') {
        _pregnancyStatus = 'prefer_not_to_say';
      } else {
        _pregnancyStatus = p;
      }
    }
    if (_pregnancyTrimester == null && global['pregnancy_trimester'] != null) {
      _pregnancyTrimester = global['pregnancy_trimester'].toString();
    }
    if (_pregnancyWeeksController.text.isEmpty && global['pregnancy_weeks'] != null) {
      _pregnancyWeeksController.text = global['pregnancy_weeks'].toString();
    }
    if (_breastfeedingStatus == null && global['breastfeeding_status'] != null) {
      final bf = global['breastfeeding_status'].toString().trim();
      final bfLower = bf.toLowerCase();
      if (bfLower == 'да' || bfLower == 'yes') {
        _breastfeedingStatus = 'Yes';
      } else if (bfLower == 'нет' || bfLower == 'no') {
        _breastfeedingStatus = 'No';
      } else if (bfLower == 'предпочитаю не отвечать' ||
          bfLower == 'prefer not to say' ||
          bfLower == 'prefer not to answer' ||
          bfLower == 'prefer_not_to_say') {
        _breastfeedingStatus = 'Prefer not to say';
      } else {
        _breastfeedingStatus = bf;
      }
    }
    if (hController.text.isEmpty && global['height'] != null) {
      hController.text = global['height'].toString();
    }
    if (wController.text.isEmpty && global['weight'] != null) {
      wController.text = global['weight'].toString();
    }
    if (global['height_confirmed_unusual'] == true) {
      _heightConfirmedUnusual = true;
    }
    if (global['weight_confirmed_unusual'] == true) {
      _weightConfirmedUnusual = true;
    }
    if (_weightChangeStatus == null && global['weight_change_status'] != null) {
      final wc = global['weight_change_status'].toString().trim();
      final wcLower = wc.toLowerCase();
      if (wcLower == 'стабильный' ||
          wcLower == 'stable' ||
          wcLower == 'weight stayed roughly the same') {
        _weightChangeStatus = 'Stable';
      } else if (wcLower == 'gained' || wcLower == 'gained weight') {
        _weightChangeStatus = 'Gained';
      } else if (wcLower == 'lost' || wcLower == 'lost weight') {
        _weightChangeStatus = 'Lost';
      } else if (wcLower == 'unknown' ||
          wcLower == "not sure / don't track") {
        _weightChangeStatus = 'Unknown';
      } else {
        _weightChangeStatus = wc;
      }
    }
    if (_weightChangeAmountController.text.isEmpty && global['weight_change_amount'] != null) {
      _weightChangeAmountController.text = global['weight_change_amount'].toString();
    }
    if (_weightChangeIntentional == null && global['weight_change_intentional'] != null) {
      _weightChangeIntentional = global['weight_change_intentional'].toString();
    }
    if (_nicotineStatus == null && global['nicotine_status'] != null) {
      final n = global['nicotine_status'].toString().trim();
      final nLower = n.toLowerCase();
      if (nLower == 'non-user' || nLower == 'never') {
        _nicotineStatus = 'Never';
      } else if (nLower == 'occasional') {
        _nicotineStatus = 'Occasional';
      } else if (nLower == 'regular' || nLower == 'active') {
        _nicotineStatus = 'Regular';
      } else if (nLower == 'quit' || nLower == 'former') {
        _nicotineStatus = 'Former';
      } else if (nLower == 'prefer not to say' ||
          nLower == 'prefer not to answer' ||
          nLower == 'prefer_not_to_say') {
        _nicotineStatus = 'Prefer not to say';
      } else {
        _nicotineStatus = n;
      }
    }
    if (_nicotineProducts.isEmpty && global['nicotine_products'] is List) {
      _nicotineProducts.addAll((global['nicotine_products'] as List).map((e) {
        final s = e.toString();
        return _legacyNicotineProductMap[s] ?? s;
      }));
    }
    if (_nicotineProductTenure.isEmpty && global['nicotine_product_tenure'] is Map) {
      (global['nicotine_product_tenure'] as Map).forEach((k, v) {
        final ks = k.toString();
        final vs = v.toString();
        _nicotineProductTenure[_legacyNicotineProductMap[ks] ?? ks] =
            _legacyNicotineTenureMap[vs] ?? vs;
      });
    }
    if (_nicotineCurrentFrequency == null && global['nicotine_current_frequency'] != null) {
      final f = global['nicotine_current_frequency'].toString();
      final mappedFreq = _legacyNicotineFreqMap[f] ?? f;
      if (_nicotineStatus == 'Regular') {
        _nicotineCurrentFrequency =
            _regularNicotineFreqOptions.contains(mappedFreq) ? mappedFreq : null;
      } else if (_nicotineStatus == 'Occasional') {
        _nicotineCurrentFrequency =
            _occasionalNicotineFreqOptions.contains(mappedFreq) ? mappedFreq : null;
      } else {
        _nicotineCurrentFrequency = mappedFreq;
      }
    }
    if (_nicotineQuantities.isEmpty && global['nicotine_quantities'] is Map) {
      (global['nicotine_quantities'] as Map).forEach((k, v) {
        final ks = k.toString();
        if (ks == 'cigarettes_per_day' && _nicotineStatus == 'Occasional') {
          return;
        }
        final vs = v.toString();
        _nicotineQuantities[ks] =
            ks == 'vape_nicotine_type' ? (_legacyVapeTypeMap[vs] ?? vs) : v;
      });
    }
    if (_nicotineQuitWhen == null && global['nicotine_quit_when'] != null) {
      final q = global['nicotine_quit_when'].toString();
      _nicotineQuitWhen = _legacyNicotineQuitMap[q] ?? q;
    }
    if (_alcoholStatus == null && global['alcohol_status'] != null) {
      final a = global['alcohol_status'].toString().trim();
      final aLower = a.toLowerCase();
      if (aLower == 'prefer not to answer' || aLower == 'prefer_not_to_say') {
        _alcoholStatus = 'Prefer not to say';
      } else {
        _alcoholStatus = a;
      }
    }
    if (_alcoholTypes.isEmpty && global['alcohol_types'] is List) {
      _alcoholTypes.addAll((global['alcohol_types'] as List).map((e) {
        final s = e.toString();
        return _legacyAlcoholTypeMap[s] ?? s;
      }));
    }
    if (_alcoholVolumes.isEmpty && global['alcohol_volumes'] is Map) {
      (global['alcohol_volumes'] as Map).forEach((k, v) {
        final ks = k.toString();
        final vs = v.toString();
        _alcoholVolumes[_legacyAlcoholTypeMap[ks] ?? ks] =
            _legacyAlcoholVolMap[vs] ?? vs;
      });
    }
    if (_alcoholCommentController.text.isEmpty &&
        (global['alcohol_comment'] != null ||
            global['user_text_alcohol'] != null ||
            global['text_alcohol'] != null)) {
      _alcoholCommentController.text =
          (global['alcohol_comment'] ??
                  global['user_text_alcohol'] ??
                  global['text_alcohol'])
              .toString();
    }
    if (_substanceTypes.isEmpty && global['substance_types'] is List) {
      _substanceTypes.addAll((global['substance_types'] as List).map((e) {
        final s = e.toString().trim();
        if (s.toLowerCase() == 'none of the above' || s.toLowerCase() == 'none') {
          return 'None';
        }
        return _legacySubstanceTypeMap[s] ?? s;
      }));
    } else if (_substanceTypes.isEmpty && global['spec_factors'] != null) {
      final sf = global['spec_factors'].toString().trim().toLowerCase();
      if (sf == 'none' || sf == 'none of the above') {
        _substanceTypes.add('None');
      }
    }
    if (_substanceLastUse == null && global['substance_last_use'] != null) {
      final lu = global['substance_last_use'].toString();
      _substanceLastUse = _legacySubstanceLastUseMap[lu] ?? lu;
    }
    if (_substanceNotesController.text.isEmpty &&
        (global['substance_notes'] != null ||
            global['user_text_spec_factors'] != null ||
            global['text_spec_factors'] != null)) {
      _substanceNotesController.text =
          (global['substance_notes'] ?? global['user_text_spec_factors'] ?? global['text_spec_factors']).toString();
    }

    // Stage 2: Sleep
    if (_sleepDuration == null && global['sleep_duration'] != null) {
      _sleepDuration = global['sleep_duration'].toString();
    }
    if (_sleepQuality == null && global['sleep_quality'] != null) {
      _sleepQuality = global['sleep_quality'].toString();
    }
    if (_selectedSleepSymptoms.isEmpty && global['sleep_symptoms'] is List) {
      _selectedSleepSymptoms.addAll((global['sleep_symptoms'] as List).map((e) => e.toString()));
    }
    if (_sleepSchedule == null && global['sleep_schedule'] != null) {
      _sleepSchedule = global['sleep_schedule'].toString();
    }
    if (_sleepNotesController.text.isEmpty && (global['sleep_schedule_notes'] != null || global['user_text_sleep'] != null || global['text_sleep'] != null)) {
      _sleepNotesController.text = (global['sleep_schedule_notes'] ?? global['user_text_sleep'] ?? global['text_sleep']).toString();
    }

    // Stage 2: Diet
    if (_dietType == null && global['diet_types'] != null) {
      _dietType = global['diet_types'].toString();
    }
    if (_dietCustomDetailsController.text.isEmpty && global['diet_custom_details'] != null) {
      _dietCustomDetailsController.text = global['diet_custom_details'].toString();
    }
    if (global['diet_excluded_foods_text'] != null && global['diet_excluded_foods_text'].toString().trim().isNotEmpty) {
      _hasExcludedFoods = true;
      _excludedFoodsCollapsed = true;
      if (_excludedFoodsController.text.isEmpty) {
        _excludedFoodsController.text = global['diet_excluded_foods_text'].toString();
      }
    }
    if (_dietMealsPerDay == null && global['diet_meals_per_day'] != null) {
      _dietMealsPerDay = global['diet_meals_per_day'].toString();
    }
    if (_dietSnacksPerDay == null && global['diet_snacks_per_day'] != null) {
      _dietSnacksPerDay = global['diet_snacks_per_day'].toString();
    }
    if (_dietStaples.isEmpty && global['diet_staples'] is List) {
      _dietStaples.addAll((global['diet_staples'] as List).map((e) => e.toString()));
    }
    if (_dietOccasionalFoods.isEmpty && global['diet_occasional_foods'] is List) {
      _dietOccasionalFoods.addAll((global['diet_occasional_foods'] as List).map((e) => e.toString()));
    }
    if (_dietFoodFrequencies.isEmpty && global['diet_food_frequencies'] is Map) {
      (global['diet_food_frequencies'] as Map).forEach((k, v) {
        _dietFoodFrequencies[k.toString()] = v.toString();
      });
    }
    if (_dietDayDescriptionController.text.isEmpty && (global['diet_day_description'] != null || global['text_diet_day'] != null)) {
      _dietDayDescriptionController.text = (global['diet_day_description'] ?? global['text_diet_day']).toString();
    }

    // Stage 2: Drinks
    if (_drinksTotalVolume == null && global['drinks_total_volume'] != null) {
      _drinksTotalVolume = global['drinks_total_volume'].toString();
    }
    if (_drinksTypes.isEmpty && global['drinks_types'] is List) {
      _drinksTypes.addAll((global['drinks_types'] as List).map((e) => e.toString()));
    }
    if (_drinksCoffeeTypes.isEmpty && global['drinks_coffee_types'] is List) {
      _drinksCoffeeTypes.addAll((global['drinks_coffee_types'] as List).map((e) => e.toString()));
      _drinksCoffeeCollapsed = true;
    }
    if (_drinksCoffeeFrequency == null && global['drinks_coffee_frequency'] != null) {
      _drinksCoffeeFrequency = global['drinks_coffee_frequency'].toString();
    }
    if (_drinksCaffeineFrequency == null && global['drinks_caffeine_frequency'] != null) {
      _drinksCaffeineFrequency = global['drinks_caffeine_frequency'].toString();
    }
    if (_drinksDayDescriptionController.text.isEmpty && (global['drinks_day_description'] != null || global['text_drinks'] != null || global['user_text_drinks'] != null)) {
      _drinksDayDescriptionController.text = (global['drinks_day_description'] ?? global['text_drinks'] ?? global['user_text_drinks']).toString();
    }

    // Stage 3: GI
    if (_giSymptoms.isEmpty && global['gi_symptoms'] is List) {
      _giSymptoms.addAll((global['gi_symptoms'] as List).map((e) => e.toString()));
    } else if (_giSymptoms.isEmpty && global['gi_signals'] != null) {
      final sig = global['gi_signals'].toString();
      if (sig.toLowerCase() == 'none' || sig.toLowerCase() == 'gi_ok') {
        _giSymptoms.add('None of the above');
      }
    }
    if (_giSymptomFrequencies.isEmpty && global['gi_symptom_details'] is Map) {
      (global['gi_symptom_details'] as Map).forEach((k, v) {
        if (v is Map) {
          final freq = v['frequency']?.toString();
          final dur = v['duration']?.toString();
          if (freq != null) _giSymptomFrequencies[k.toString()] = freq;
          if (dur != null) _giSymptomDurations[k.toString()] = dur;
        }
      });
    }
    if (_giDetailsController.text.isEmpty && (global['user_text_gi_signals'] != null || global['text_gi_signals'] != null)) {
      _giDetailsController.text = (global['user_text_gi_signals'] ?? global['text_gi_signals']).toString();
    }

    // Stage 3: Work
    if (_workOccupationController.text.isEmpty && global['work_occupation'] != null) {
      _workOccupationController.text = global['work_occupation'].toString();
    }
    if (_workActivity == null && global['work_type'] != null) {
      _workActivity = global['work_type'].toString();
    }
    if (_workSchedule == null && global['work_schedule'] != null) {
      _workSchedule = global['work_schedule'].toString();
    }
    if (_workStress == null && global['work_stress'] != null) {
      _workStress = global['work_stress'].toString();
    }
    if (_workNotesController.text.isEmpty && (global['user_text_work'] != null || global['text_work'] != null)) {
      _workNotesController.text = (global['user_text_work'] ?? global['text_work']).toString();
    }

    // Stage 3: Activity
    if (_sportLevel == null && global['sport_level'] != null) {
      _sportLevel = global['sport_level'].toString();
    }
    if (_activityDaysPerWeek == null && global['activity_days_per_week'] != null) {
      _activityDaysPerWeek = global['activity_days_per_week'].toString();
    }
    if (_activityDurationMinutes == null && global['activity_duration_minutes'] != null) {
      _activityDurationMinutes = global['activity_duration_minutes'].toString();
    }
    if (_activityTypes.isEmpty && global['activity_types'] is List) {
      _activityTypes.addAll((global['activity_types'] as List).map((e) => e.toString()));
    }
    if (_activityOtherController.text.isEmpty && global['activity_other_details'] != null) {
      _activityOtherController.text = global['activity_other_details'].toString();
    }
    if (_activityNotesController.text.isEmpty && (global['user_text_sport'] != null || global['text_sport'] != null)) {
      _activityNotesController.text = (global['user_text_sport'] ?? global['text_sport']).toString();
    }

    // Stage 4: Chronic Conditions
    if (_chronicCategories.isEmpty && global['chronic_categories'] is List) {
      _chronicCategories.addAll((global['chronic_categories'] as List).map((e) => e.toString()));
    } else if (_chronicCategories.isEmpty && global['chronic_diseases'] != null) {
      final cd = global['chronic_diseases'].toString().trim().toLowerCase();
      if (cd == 'none' || cd == 'none of the above') {
        _chronicCategories.add('None of the above');
      }
    }
    if (_chronicConditionDetails.isEmpty && global['chronic_condition_details'] is Map) {
      (global['chronic_condition_details'] as Map).forEach((k, v) {
        if (v is Map) {
          final cat = k.toString();
          final detailMap = <String, String>{};
          v.forEach((ik, iv) => detailMap[ik.toString()] = iv.toString());
          if (cat == 'Cancer or oncological history' &&
              (!detailMap.containsKey('onco_status') || detailMap['onco_status']!.isEmpty) &&
              global['onco_status'] != null) {
            detailMap['onco_status'] = global['onco_status'].toString();
          }
          _chronicConditionDetails[cat] = detailMap;
          if (detailMap['diagnosis'] != null) {
            _getMapController(_chronicDiagnosisControllers, cat).text = detailMap['diagnosis']!;
          }
          if (detailMap['diagnosed_when'] != null) {
            _getMapController(_chronicWhenControllers, cat).text = detailMap['diagnosed_when']!;
          }
          if (detailMap['current_symptoms_text'] != null) {
            _getMapController(_chronicSymptomsControllers, cat).text = detailMap['current_symptoms_text']!;
          }
        }
      });
    }
    if (_chronicNotesController.text.isEmpty && (global['user_text_chronic_diseases'] != null || global['text_chronic_diseases'] != null)) {
      _chronicNotesController.text = (global['user_text_chronic_diseases'] ?? global['text_chronic_diseases']).toString();
    }

    // Stage 4: Recent Events
    if (_recentEvents.isEmpty && global['recent_events'] is List) {
      _recentEvents.addAll((global['recent_events'] as List).map((e) => e.toString()));
    } else if (_recentEvents.isEmpty && global['recent_illness'] != null) {
      final ri = global['recent_illness'].toString().trim().toLowerCase();
      if (ri == 'none' || ri == 'none of the above') {
        _recentEvents.add('None of the above');
      }
    }
    if (_recentEventDetails.isEmpty && global['recent_event_details'] is Map) {
      (global['recent_event_details'] as Map).forEach((k, v) {
        if (v is Map) {
          final ev = k.toString();
          final detailMap = <String, String>{};
          v.forEach((ik, iv) => detailMap[ik.toString()] = iv.toString());
          _recentEventDetails[ev] = detailMap;
          if (detailMap['details'] != null) {
            _getMapController(_recentDetailsControllers, ev).text = detailMap['details']!;
          }
        }
      });
    }
    if (_recentNotesController.text.isEmpty && (global['user_text_recent_illness'] != null || global['text_recent_illness'] != null)) {
      _recentNotesController.text = (global['user_text_recent_illness'] ?? global['text_recent_illness']).toString();
    }

    // Stage 4: Infectious Disease History
    if (_infectiousHistoryStatus == null && global['infectious_history_status'] != null) {
      _infectiousHistoryStatus = global['infectious_history_status'].toString();
    } else if (_infectiousHistoryStatus == null && global['critical_infections'] != null) {
      final ci = global['critical_infections'].toString().trim().toLowerCase();
      if (ci == 'none' || ci == 'no' || ci == 'no chronic infections (negative)') {
        _infectiousHistoryStatus =
            'I have not been diagnosed with any of these infections';
      }
    }
    if (_infectiousDiagnosed.isEmpty && global['infectious_diagnosed'] is List) {
      _infectiousDiagnosed.addAll((global['infectious_diagnosed'] as List).map((e) => e.toString()));
    }
    if (_infectiousDiagnosedNotesController.text.isEmpty &&
        (global['user_text_critical_infections'] != null || global['text_critical_infections'] != null)) {
      _infectiousDiagnosedNotesController.text =
          (global['user_text_critical_infections'] ?? global['text_critical_infections']).toString();
    }
    if (_infectiousTestedNegative.isEmpty && global['infectious_tested_negative'] is List) {
      _infectiousTestedNegative.addAll((global['infectious_tested_negative'] as List).map((e) => e.toString()));
    }
    if (_infectiousLastTestedController.text.isEmpty && global['infectious_last_tested'] != null) {
      _infectiousLastTestedController.text = global['infectious_last_tested'].toString();
    }

    // Stage 5: Family History & Heredity
    if (_familyHistoryStatus == null && global['family_history_status'] != null) {
      _familyHistoryStatus = global['family_history_status'].toString();
    } else if (_familyHistoryStatus == null && global['heredity_risks'] != null) {
      final hr = global['heredity_risks'].toString().trim().toLowerCase();
      if (hr == 'none' || hr == 'no') {
        _familyHistoryStatus = 'No, as far as I know';
      }
    }
    if (_familyRelatives.isEmpty && global['family_history_relatives'] is List) {
      _familyRelatives.addAll((global['family_history_relatives'] as List).map((e) => e.toString()));
    }
    if (_familyRelativeConditions.isEmpty && global['family_history_details'] is Map) {
      (global['family_history_details'] as Map).forEach((k, v) {
        if (v is Map) {
          final rel = k.toString();
          if (v['conditions'] is List) {
            _familyRelativeConditions[rel] =
                (v['conditions'] as List).map((e) => e.toString()).toSet();
          }
          if (v['details'] != null) {
            _getMapController(_familyDetailsControllers, rel).text = v['details'].toString();
          }
          if (rel == 'Other blood relatives' && v['relationship_detail'] != null) {
            _familyOtherRelController.text = v['relationship_detail'].toString();
          }
        }
      });
    }

    // Stage 5: Medications, Vitamins & Supplements
    if (_medicationsStatus == null && global['medications_status'] != null) {
      _medicationsStatus = global['medications_status'].toString();
    } else if (_medicationsStatus == null && global['medications'] != null) {
      final md = global['medications'].toString().trim().toLowerCase();
      if (md == 'none' || md == 'no') {
        _medicationsStatus = 'No';
      }
    }
    if (_medicationCategories.isEmpty && global['medication_categories'] is List) {
      _medicationCategories.addAll((global['medication_categories'] as List).map((e) => e.toString()));
    }
    if (global['medication_details'] is Map) {
      (global['medication_details'] as Map).forEach((k, v) {
        if (v is Map) {
          final cat = k.toString();
          final nameCtrl = _getMapController(_medicationNameControllers, cat);
          final courseCtrl = _getMapController(_medicationCourseControllers, cat);
          if (nameCtrl.text.isEmpty && v['names'] != null) {
            nameCtrl.text = v['names'].toString();
          }
          if (courseCtrl.text.isEmpty && v['course'] != null) {
            courseCtrl.text = v['course'].toString();
          }
        }
      });
    }
  }

  void _resetLocalState({int targetPage = 0}) {
    _cancelPendingScrollCallbacks();
    _ageGateSelectedCards.clear();
    _selectedGender = null;
    _multiSelect.clear();
    _customInputController.clear();
    hController.clear();
    wController.clear();
    _ageConfirmedUnusual = false;
    _ageConfirmedUnusual = false;
    _clearBioInlineErrors();
    _clearStage2InlineErrors();
    _clearStage3InlineErrors();
    _clearStage4InlineErrors();
    _pregnancyStatus = null;
    _pregnancyTrimester = null;
    _pregnancyWeeksController.clear();
    _breastfeedingStatus = null;
    _heightConfirmedUnusual = false;
    _weightConfirmedUnusual = false;
    _weightChangeStatus = null;
    _weightChangeAmountController.clear();
    _weightChangeIntentional = null;
    _nicotineStatus = null;
    _nicotineProducts.clear();
    _nicotineProductTenure.clear();
    _nicotineCurrentFrequency = null;
    _nicotineQuantities.clear();
    _nicotineQuitWhen = null;
    _nicotineSubStep = 0;
    _alcoholStatus = null;
    _alcoholTypes.clear();
    _alcoholVolumes.clear();
    _alcoholCommentController.clear();
    _alcoholSubStep = 0;
    _substanceTypes.clear();
    _substanceLastUse = null;
    _substanceNotesController.clear();
    _sleepDuration = null;
    _sleepQuality = null;
    _selectedSleepSymptoms.clear();
    _sleepSchedule = null;
    _sleepNotesController.clear();
    _dietType = null;
    _dietCustomDetailsController.clear();
    _hasExcludedFoods = false;
    _excludedFoodsCollapsed = false;
    _excludedFoodsController.clear();
    _dietMealsPerDay = null;
    _dietSnacksPerDay = null;
    _dietStaples.clear();
    _dietOccasionalFoods.clear();
    _dietFoodFrequencies.clear();
    _activeOccasionalFood = null;
    _dietDayDescriptionController.clear();
    _drinksTotalVolume = null;
    _drinksTypes.clear();
    _drinksCoffeeCollapsed = false;
    _drinksCoffeeTypes.clear();
    _drinksCoffeeFrequency = null;
    _drinksCaffeineFrequency = null;
    _drinksDayDescriptionController.clear();
    _giSymptoms.clear();
    _giSymptomFrequencies.clear();
    _giSymptomDurations.clear();
    _activeGiSymptom = null;
    _giDetailsController.clear();
    _workOccupationController.clear();
    _workActivity = null;
    _workSchedule = null;
    _workStress = null;
    _workNotesController.clear();
    _sportLevel = null;
    _activityDaysPerWeek = null;
    _activityDurationMinutes = null;
    _activityTypes.clear();
    _activityOtherController.clear();
    _activityNotesController.clear();
    _chronicCategories.clear();
    _chronicConditionDetails.clear();
    for (final c in _chronicDiagnosisControllers.values) { c.clear(); }
    for (final c in _chronicWhenControllers.values) { c.clear(); }
    for (final c in _chronicSymptomsControllers.values) { c.clear(); }
    _activeChronicCategory = null;
    _chronicNotesController.clear();
    _recentEvents.clear();
    _recentEventDetails.clear();
    for (final c in _recentDetailsControllers.values) { c.clear(); }
    _activeRecentEvent = null;
    _recentNotesController.clear();
    _infectiousHistoryStatus = null;
    _infectiousDiagnosed.clear();
    _infectiousDiagnosedNotesController.clear();
    _infectiousTestedNegative.clear();
    _infectiousLastTestedController.clear();
    _familyHistoryStatus = null;
    _familyRelatives.clear();
    _familyRelativeConditions.clear();
    for (final c in _familyDetailsControllers.values) { c.clear(); }
    _familyOtherRelController.clear();
    _activeFamilyRelative = null;
    _medicationsStatus = null;
    _medicationCategories.clear();
    for (final c in _medicationNameControllers.values) { c.clear(); }
    for (final c in _medicationCourseControllers.values) { c.clear(); }
    _medicationDraftArchive.clear();
    _activeMedicationCategory = null;
    _isSmokingBranch = false;
    _isSmokingFrequencyBranch = false;
    _isAlcoholBranch = false;
    _isSubmitting = false;
    _hasNavigatedAfterSubmit = false;
    _clearError(immediate: true);
    _currentPage = targetPage;
    if (_controller.hasClients) {
      _controller.jumpToPage(targetPage);
    }
  }

  void _showError(String message) {
    _errorDismissTimer?.cancel();
    final int seq = ++_errorSequence;
    if (mounted) {
      setState(() {
        _currentError = message;
      });
    } else {
      _currentError = message;
    }
    _errorAnimationController.forward(from: 0.0);
    _errorDismissTimer = Timer(const Duration(seconds: 3), () {
      if (!mounted || seq != _errorSequence) return;
      _errorAnimationController.reverse().then((_) {
        if (!mounted || seq != _errorSequence) return;
        setState(() {
          _currentError = null;
        });
      });
    });
  }

  void _clearError({bool immediate = false}) {
    _errorDismissTimer?.cancel();
    _errorSequence++;
    if (_currentError == null && _errorAnimationController.value == 0) {
      return;
    }
    if (immediate) {
      _errorAnimationController.reset();
      if (mounted) {
        setState(() {
          _currentError = null;
        });
      } else {
        _currentError = null;
      }
      return;
    }
    final int seq = _errorSequence;
    _errorAnimationController.reverse().then((_) {
      if (!mounted || seq != _errorSequence) return;
      setState(() {
        _currentError = null;
      });
    });
  }

  void _clearVaultTextKeysIfPresent(VaultService vault, List<String> keys) {
    final global = vault.getSystemContext('global');
    final keysToRemove = keys
        .where((k) => global.containsKey(k) || global.containsKey('text_$k'))
        .toList();
    if (keysToRemove.isNotEmpty) {
      vault.removeAnamnesisKeys(keysToRemove);
    }
  }

  void _clearVaultNestedMapField(
    VaultService vault,
    String vaultMapKey,
    String entryKey,
    String fieldKey,
  ) {
    final global = vault.getSystemContext('global');
    final rawMap = global[vaultMapKey];
    if (rawMap is! Map || rawMap[entryKey] is! Map) return;
    final entry = rawMap[entryKey] as Map;
    if (!entry.containsKey(fieldKey)) return;

    final updatedOuter = <String, dynamic>{};
    rawMap.forEach((k, v) {
      if (v is Map) {
        updatedOuter[k.toString()] = Map<String, dynamic>.from(
          v.map((ik, iv) => MapEntry(ik.toString(), iv)),
        );
      } else {
        updatedOuter[k.toString()] = v;
      }
    });
    (updatedOuter[entryKey] as Map<String, dynamic>).remove(fieldKey);
    vault.saveAnamnesis(vaultMapKey, updatedOuter);
  }

  void _previousPage() {
    if (_isSubmitting) return;
    _cancelPendingScrollCallbacks();
    if (_currentPage == 3 && _nicotineSubStep > 0) {
      _clearError(immediate: true);
      setState(() {
        _nicotineSubStep = 0;
        _clearStage2InlineErrors();
      });
      return;
    }
    if (_currentPage == 4 && _alcoholSubStep > 0) {
      _clearError(immediate: true);
      setState(() {
        _alcoholSubStep = 0;
        _clearStage2InlineErrors();
      });
      return;
    }
    if (_currentPage > 1) {
      _clearError(immediate: true);
      setState(() {
        _clearStage2InlineErrors();
        _clearStage3InlineErrors();
        _clearStage4InlineErrors();
        _nicotineSubStep = 0;
        _alcoholSubStep = 0;
        _activeOccasionalFood = null;
        _activeGiSymptom = null;
        _activeChronicCategory = null;
        _activeRecentEvent = null;
        _activeFamilyRelative = null;
        _activeMedicationCategory = null;
      });
      final int prevPage = _currentPage - 1;
      if (prevPage >= 1 && prevPage <= 16) {
        context.read<VaultService>().saveAnamnesis('anamnesis_last_page', prevPage);
      }
      _controller.previousPage(
        duration: const Duration(milliseconds: 400),
        curve: Curves.easeInOut,
      );
    }
  }

  final Set<String> _multiSelect = {};

  // --- CONTROLLERS ---
  final TextEditingController _customInputController = TextEditingController();
  final TextEditingController hController = TextEditingController(); // Height
  final TextEditingController wController = TextEditingController(); // Weight

  @override
  void initState() {
    super.initState();
    _currentPage = (widget.initialPage ?? 0).clamp(0, _totalPages - 1);
    _controller = PageController(initialPage: _currentPage);
    _errorAnimationController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 220),
      reverseDuration: const Duration(milliseconds: 220),
    );
    _errorOpacity = CurvedAnimation(
      parent: _errorAnimationController,
      curve: Curves.easeOutCubic,
      reverseCurve: Curves.easeInCubic,
    );
    _errorSlide = Tween<Offset>(
      begin: const Offset(0, 0.25),
      end: Offset.zero,
    ).animate(CurvedAnimation(
      parent: _errorAnimationController,
      curve: Curves.easeOutCubic,
      reverseCurve: Curves.easeInCubic,
    ));
  }

  @override
  void dispose() {
    _isScreenDisposed = true;
    _cancelPendingScrollCallbacks();
    _errorDismissTimer?.cancel();
    _errorAnimationController.dispose();
    _controller.dispose();
    _customInputController.dispose();
    hController.dispose();
    wController.dispose();
    _pregnancyWeeksController.dispose();
    _weightChangeAmountController.dispose();
    _alcoholCommentController.dispose();
    _substanceNotesController.dispose();
    _sleepNotesController.dispose();
    _dietCustomDetailsController.dispose();
    _excludedFoodsController.dispose();
    _dietDayDescriptionController.dispose();
    _drinksDayDescriptionController.dispose();
    _giDetailsController.dispose();
    _workOccupationController.dispose();
    _workNotesController.dispose();
    _activityOtherController.dispose();
    _activityNotesController.dispose();
    _chronicNotesController.dispose();
    for (final c in _chronicDiagnosisControllers.values) { c.dispose(); }
    for (final c in _chronicWhenControllers.values) { c.dispose(); }
    for (final c in _chronicSymptomsControllers.values) { c.dispose(); }
    _recentNotesController.dispose();
    for (final c in _recentDetailsControllers.values) { c.dispose(); }
    _infectiousDiagnosedNotesController.dispose();
    _infectiousLastTestedController.dispose();
    for (final c in _familyDetailsControllers.values) { c.dispose(); }
    _familyOtherRelController.dispose();
    for (final c in _medicationNameControllers.values) { c.dispose(); }
    for (final c in _medicationCourseControllers.values) { c.dispose(); }
    super.dispose();
  }

  void _dismissKeyboard() {
    final FocusScopeNode currentScope = FocusScope.of(context);
    if (!currentScope.hasPrimaryFocus && currentScope.focusedChild != null) {
      currentScope.unfocus();
    } else {
      FocusManager.instance.primaryFocus?.unfocus();
    }
  }

  Future<void> _handleUseServerDraftConflict() async {
    final VaultService vault = context.read<VaultService>();
    await vault.resolveDraftConflictUseServer();
    if (!mounted) return;
    final int savedPage =
        (vault.getSystemContext('global')['anamnesis_last_page'] as num?)
                ?.toInt() ??
            (vault.draftConfirmedCard + 1);
    final int targetPage = savedPage.clamp(1, _totalPages - 1);
    _resetLocalState(targetPage: targetPage);
    _restoreLocalStateFromVault(vault);
    if (_controller.hasClients) {
      _controller.jumpToPage(targetPage);
    }
  }

  Future<void> _handleKeepLocalDraftConflict() async {
    final VaultService vault = context.read<VaultService>();
    AegisApiClient? apiClient;
    AuthSessionManager? auth;
    try {
      apiClient = Provider.of<AegisApiClient>(context, listen: false);
    } catch (_) {}
    try {
      auth = Provider.of<AuthSessionManager>(context, listen: false);
    } catch (_) {}
    if (apiClient == null) return;
    await vault.resolveDraftConflictKeepLocal(
      apiClient: apiClient,
      authSessionManager: auth,
    );
  }

  Widget _buildDraftConflictBanner() {
    return Container(
      key: const Key('anamnesis_draft_conflict_banner'),
      margin: const EdgeInsets.fromLTRB(16, 8, 16, 4),
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: const Color(0xFF141D2B),
        borderRadius: BorderRadius.circular(14),
        border: Border.all(color: const Color(0xFF00E5FF), width: 1.2),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Text(
            'Synced Anamnesis Draft Differs',
            style: TextStyle(
              color: Color(0xFF00E5FF),
              fontSize: 13,
              fontWeight: FontWeight.w700,
            ),
          ),
          const SizedBox(height: 4),
          const Text(
            'A newer draft exists on the server. Choose which draft to keep before continuing.',
            style: TextStyle(
              color: Colors.white70,
              fontSize: 12,
              height: 1.3,
            ),
          ),
          const SizedBox(height: 10),
          Row(
            children: [
              Expanded(
                child: OutlinedButton(
                  key: const Key('draft_conflict_use_server_btn'),
                  onPressed: _handleUseServerDraftConflict,
                  style: OutlinedButton.styleFrom(
                    side: const BorderSide(color: Color(0xFF00E5FF)),
                    foregroundColor: const Color(0xFF00E5FF),
                  ),
                  child: const Text('Use Server Draft'),
                ),
              ),
              const SizedBox(width: 10),
              Expanded(
                child: ElevatedButton(
                  key: const Key('draft_conflict_keep_local_btn'),
                  onPressed: _handleKeepLocalDraftConflict,
                  style: ElevatedButton.styleFrom(
                    backgroundColor: const Color(0xFF00E5FF),
                    foregroundColor: const Color(0xFF0A0E17),
                  ),
                  child: const Text('Keep Device Draft'),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }

  Future<void> _checkPendingM1OnScreenResume({
    required String? expectedPatientId,
    required int expectedEpoch,
  }) async {
    if (!mounted || _isScreenDisposed || _isSubmitting || _hasNavigatedAfterSubmit) {
      return;
    }
    AuthSessionManager? auth;
    AegisApiClient? apiClient;
    VaultService? vault;
    try {
      auth = Provider.of<AuthSessionManager?>(context, listen: false);
      apiClient = Provider.of<AegisApiClient?>(context, listen: false);
      vault = Provider.of<VaultService>(context, listen: false);
    } catch (_) {
      return;
    }
    if (auth == null || !auth.isAuthenticated || apiClient == null) return;
    if (vault.activePatientId != expectedPatientId ||
        vault.sessionEpoch != expectedEpoch ||
        !vault.hasPendingM1Submission) {
      return;
    }

    final result = await vault.checkPendingM1RecoveryStatus(
      apiClient: apiClient,
      authSessionManager: auth,
      pollIfInFlight: false,
      shouldContinuePolling: () =>
          mounted &&
          !_isScreenDisposed &&
          vault!.activePatientId == expectedPatientId &&
          vault.sessionEpoch == expectedEpoch,
    );

    if (!mounted ||
        _isScreenDisposed ||
        vault.activePatientId != expectedPatientId ||
        vault.sessionEpoch != expectedEpoch ||
        result == null) {
      return;
    }

    if (result.isSuccess) {
      _clearError(immediate: true);
      if (!_hasNavigatedAfterSubmit) {
        _hasNavigatedAfterSubmit = true;
        widget.onM1Completed?.call();
        if (!widget.managedByRootGate && mounted) {
          Navigator.pushReplacement(
            context,
            MaterialPageRoute(
              builder: (context) => const SmartWatchImportScreen(),
            ),
          );
        }
      }
    } else if (result.status == AnamnesisSyncStatus.inFlight ||
        result.status == AnamnesisSyncStatus.uncertain) {
      setState(() {
        _m1RecoveryNoticeMessage = result.errorMessage;
      });
    }
  }

  Widget _buildPendingM1StatusBanner(String message, {required bool isInFlight}) {
    return Container(
      key: Key(isInFlight
          ? 'anamnesis_in_flight_banner'
          : 'anamnesis_recovery_status_banner'),
      margin: const EdgeInsets.fromLTRB(16, 8, 16, 4),
      padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
      decoration: BoxDecoration(
        color: isInFlight ? const Color(0xEB081922) : const Color(0xEB151822),
        borderRadius: BorderRadius.circular(14),
        border: Border.all(
          color: isInFlight
              ? const Color(0x8C00E5FF)
              : AegisAnamnesisTokens.warningBorder,
          width: 1.1,
        ),
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.center,
        children: [
          if (isInFlight)
            const SizedBox(
              width: 18,
              height: 18,
              child: CircularProgressIndicator(
                strokeWidth: 2,
                color: AegisAnamnesisTokens.bioCyan,
              ),
            )
          else
            const Icon(
              Icons.info_outline_rounded,
              color: AegisAnamnesisTokens.warningText,
              size: 20,
            ),
          const SizedBox(width: 10),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              mainAxisSize: MainAxisSize.min,
              children: [
                Text(
                  isInFlight ? 'SERVER PROCESSING //' : 'PENDING RECOVERY //',
                  style: TextStyle(
                    color: isInFlight
                        ? AegisAnamnesisTokens.bioCyan
                        : AegisAnamnesisTokens.warningText,
                    fontFamily: 'monospace',
                    fontSize: 11,
                    fontWeight: FontWeight.w700,
                    letterSpacing: 1.0,
                  ),
                ),
                const SizedBox(height: 2),
                Text(
                  message,
                  style: const TextStyle(
                    color: Color(0xFFF2F7FA),
                    fontSize: 13,
                    height: 1.3,
                  ),
                ),
              ],
            ),
          ),
        ],
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final double progress = ((_currentPage) / (_totalPages - 1)).clamp(0.0, 1.0);
    final vaultWatch = context.watch<VaultService>();
    final bool hasDraftConflict = vaultWatch.hasDraftSyncConflict;
    final bool showInFlightHud =
        vaultWatch.isM1InFlightOnServer ||
        (vaultWatch.m1InFlightStatusMessage != null &&
            vaultWatch.m1InFlightStatusMessage!.isNotEmpty);
    final String? statusBannerMessage = showInFlightHud
        ? (vaultWatch.m1InFlightStatusMessage ??
            'Server is processing your anamnesis. Checking status...')
        : (_m1RecoveryNoticeMessage ??
            (vaultWatch.anamnesisSyncStatus == AnamnesisSyncStatus.uncertain
                ? (vaultWatch.m1RecoveryBlockerMessage ??
                    vaultWatch.anamnesisSyncError)
                : null));

    return PopScope(
      canPop: !_isSubmitting && _currentPage <= 1,
      onPopInvokedWithResult: (didPop, _) {
        if (didPop || _isSubmitting) return;
        if (_currentPage > 1) {
          _previousPage();
        }
      },
      child: Scaffold(
      backgroundColor: (_currentPage >= 0 && _currentPage <= 16)
          ? AegisAnamnesisTokens.bgDeepObsidian
          : const Color(0xFF1A1A1A),
      body: GestureDetector(
        behavior: HitTestBehavior.translucent,
        onTap: _dismissKeyboard,
        child: SafeArea(
          child: Stack(
          children: [
            Column(
              children: [
                if (_currentPage >= 1 && _currentPage <= 16)
                  AnamnesisStepHeader(
                    stepNumber: _currentPage,
                    totalSteps: _totalPages - 1,
                    stepName: AnamnesisStepHeader.stepNameForPage(_currentPage),
                    progress: progress,
                    onBack: (_isSubmitting || _currentPage <= 1)
                        ? null
                        : _previousPage,
                  )
                else if (_currentPage > 0) ...[
                  LinearProgressIndicator(
                    value: progress,
                    backgroundColor: Colors.white10,
                    valueColor: const AlwaysStoppedAnimation<Color>(Colors.greenAccent),
                    minHeight: 4,
                  ),
                  Align(
                    alignment: Alignment.centerLeft,
                    child: IconButton(
                      icon: const Icon(Icons.arrow_back, color: Colors.white70),
                      onPressed: _isSubmitting ? null : _previousPage,
                      tooltip: 'Back',
                    ),
                  ),
                ],
                if (hasDraftConflict) _buildDraftConflictBanner(),
                if (statusBannerMessage != null && _currentError == null)
                  _buildPendingM1StatusBanner(
                    statusBannerMessage,
                    isInFlight: showInFlightHud,
                  ),
                Expanded(
                  child: PageView(
                    controller: _controller,
                    physics: const NeverScrollableScrollPhysics(),
                    onPageChanged: (page) {
                      _cancelPendingScrollCallbacks();
                      _clearError(immediate: true);
                      setState(() => _currentPage = page);
                    },
                    children: [
                      _stepAgeGate(), // 0
                      _stepBioProfile(), // 1
                      _stepDimensions(), // 2
                      _stepNicotine(), // 3
                      _stepAlcohol(), // 4
                      _stepSpecFactors(), // 5
                      _stepSleep(), // 6
                      _stepDiet(), // 7
                      _stepDrinks(), // 8
                      _stepGISignals(), // 9
                      _stepWorkMode(), // 10
                      _stepSport(), // 10.1
                      _stepChronic(), // 11
                      _stepRecentEvents(), // 12
                      _stepSafeSpace(), // 13
                      _stepHeredity(), // 14
                      _stepMeds(), // 15
                      _stepFinal(), // Finish
                    ],
                  ),
                ),
              ],
            ),
            if (_currentError != null)
              Positioned(
                left: 16,
                right: 16,
                bottom: (_currentPage >= 1 && _currentPage <= 16) ? 90 : 12,
                child: SlideTransition(
                  position: _errorSlide,
                  child: FadeTransition(
                    opacity: _errorOpacity,
                    child: Material(
                      color: Colors.transparent,
                      child: AnamnesisErrorBanner(
                        key: const Key('anamnesis_error_banner'),
                        message: _currentError!,
                        onDismiss: () => _clearError(),
                      ),
                    ),
                  ),
                ),
              ),
          ],
        ),
      ),
      ),
      ),
    );
  }

  // --- UI ELEMENTS ---

  Widget _wrapper({required List<Widget> children}) {
    return SingleChildScrollView(
      // Adding bottom padding so the keyboard doesn't cover the button
      padding: EdgeInsets.only(
          left: 30,
          right: 30,
          top: 40,
          bottom: MediaQuery.of(context).viewInsets.bottom + 20
      ),
      child: Column(
        mainAxisAlignment: MainAxisAlignment.center,
        children: [
          ...children,
        ],
      ),
    );
  }

  Widget _buildTitle(String text) {
    return Text(text, textAlign: TextAlign.center, style: const TextStyle(color: Colors.white, fontSize: 24, fontWeight: FontWeight.bold));
  }

  Widget _buildSubtitle(String text) {
    return Padding(
      padding: const EdgeInsets.only(top: 15, bottom: 30),
      child: Text(text, textAlign: TextAlign.center, style: const TextStyle(color: Colors.white60, fontSize: 15, height: 1.5)),
    );
  }

  // Button with choice fixation (for gender and others)
  Widget _buildSelectableOption(String label, bool isSelected, VoidCallback onTap) {
    return Padding(
      padding: const EdgeInsets.only(bottom: 12),
      child: SizedBox(
        width: double.infinity,
        height: 55,
        child: OutlinedButton(
          style: OutlinedButton.styleFrom(
            backgroundColor: isSelected ? Colors.greenAccent.withOpacity(0.1) : Colors.transparent,
            side: BorderSide(color: isSelected ? Colors.greenAccent : Colors.white24, width: isSelected ? 2 : 1),
            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
          ),
          onPressed: onTap,
          child: Text(label, style: TextStyle(color: isSelected ? Colors.greenAccent : Colors.white, fontSize: 16)),
        ),
      ),
    );
  }

  Widget _buildCheckOption(String label, String key) {
    bool isSelected = _multiSelect.contains(key);

    return _buildSelectableOption(label, isSelected, () {
      setState(() {
        // List of all placeholders (Added safe_clear)
        final noneKeys = [
          'spec_none', 'chr_none', 'hab_balance', 'gi_ok',
          'ill_ok', 'safe_none', 'safe_clear', 'her_none', 'med_none'
        ];

        // 1. "CLEAR ALL" LOGIC (Placeholders)
        if (noneKeys.contains(key)) {
          if (isSelected) {
            // If it was already selected — just unselect it
            _multiSelect.remove(key);
          } else {
            // If not selected — clear everything and select it
            _multiSelect.clear();
            _multiSelect.add(key);
            _customInputController.clear();
          }
        }
        // 2. OTHER LOGIC (Vegan and others...)
        else {
          // Remove all possible placeholders when choosing a specific item
          _multiSelect.removeWhere((item) => noneKeys.contains(item));

          if (key == 'diet_vegan') {
            _multiSelect.remove('diet_meat');
            _multiSelect.remove('diet_fish');
            _multiSelect.remove('diet_milk');
            _multiSelect.add(key);
          } else {
            if (['diet_meat', 'diet_fish', 'diet_milk'].contains(key)) {
              _multiSelect.remove('diet_vegan');
            }

            if (isSelected) {
              _multiSelect.remove(key);
            } else {
              _multiSelect.add(key);
            }
          }
        }
      });
    });
  }

  // --- CARDS ---

  Widget _stepAgeGate() {
    final bool allSelected = _ageGateSelectedCards.length == 3;

    return Stack(
      fit: StackFit.expand,
      children: [
        // Subtle Bio-Cyan radial backlight behind the consent cards (#003B4D @ 18%, blur ~120px)
        Positioned.fill(
          child: IgnorePointer(
            child: Center(
              child: Container(
                width: 300,
                height: 300,
                decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  gradient: RadialGradient(
                    colors: [
                      const Color(0xFF003B4D).withValues(alpha: 0.18),
                      const Color(0xFF003B4D).withValues(alpha: 0.0),
                    ],
                  ),
                  boxShadow: [
                    BoxShadow(
                      color: const Color(0xFF003B4D).withValues(alpha: 0.18),
                      blurRadius: 120,
                      spreadRadius: 36,
                    ),
                  ],
                ),
              ),
            ),
          ),
        ),
        LayoutBuilder(
          builder: (context, constraints) {
            return SingleChildScrollView(
              clipBehavior: Clip.none,
              padding: const EdgeInsets.fromLTRB(24, 18, 24, 40),
              child: ConstrainedBox(
                constraints: BoxConstraints(
                  minHeight: (constraints.maxHeight - 58).clamp(0.0, double.infinity),
                ),
                child: Column(
                  mainAxisAlignment: MainAxisAlignment.spaceBetween,
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Column(
                      crossAxisAlignment: CrossAxisAlignment.stretch,
                      children: [
                        const Text(
                          'Clinical & Age Clearance',
                          textAlign: TextAlign.center,
                          style: TextStyle(
                            color: Color(0xFFF2F7FA),
                            fontSize: 28,
                            fontWeight: FontWeight.w600,
                            letterSpacing: -0.3,
                            height: 1.2,
                          ),
                        ),
                        const SizedBox(height: 10),
                        const Text(
                          'Acknowledge operational parameters to initialize telemetry',
                          textAlign: TextAlign.center,
                          style: TextStyle(
                            color: Color(0xFF7E92A6),
                            fontSize: 16,
                            fontWeight: FontWeight.w400,
                            height: 1.35,
                          ),
                        ),
                        const SizedBox(height: 22),
                        _buildAgeGateCard(
                          index: 0,
                          cardKey: const Key('age_gate_card_0'),
                          title: 'Adult Physiology (18+)',
                          subtitle: 'Calibrated strictly for adult reference ranges',
                          iconPainter: _AgeShieldIconPainter(),
                        ),
                        const SizedBox(height: 12),
                        _buildAgeGateCard(
                          index: 1,
                          cardKey: const Key('age_gate_card_1'),
                          title: 'Informational AI Synthesis',
                          subtitle: 'Not a substitute for emergency or clinical diagnosis',
                          iconPainter: _ClinicalSynthesisIconPainter(),
                        ),
                        const SizedBox(height: 12),
                        _buildAgeGateCard(
                          index: 2,
                          cardKey: const Key('age_gate_card_2'),
                          title: 'Encrypted Biometric Vault',
                          subtitle: 'Zero-knowledge local and cloud telemetry processing',
                          iconPainter: _BiometricVaultIconPainter(),
                        ),
                        const SizedBox(height: 8),
                        // Preserve fixed slot height so hiding SELECT ALL causes zero vertical jump
                        SizedBox(
                          height: 36,
                          child: allSelected
                              ? null
                              : Align(
                                  alignment: Alignment.centerRight,
                                  child: TextButton(
                                    key: const Key('age_gate_select_all_button'),
                                    onPressed: () {
                                      setState(() {
                                        _ageGateSelectedCards.addAll(const [0, 1, 2]);
                                      });
                                    },
                                    style: TextButton.styleFrom(
                                      foregroundColor: const Color(0xFF00E5FF),
                                      padding: const EdgeInsets.symmetric(
                                        horizontal: 12,
                                        vertical: 8,
                                      ),
                                      minimumSize: const Size(48, 36),
                                      tapTargetSize: MaterialTapTargetSize.shrinkWrap,
                                      shape: RoundedRectangleBorder(
                                        borderRadius: BorderRadius.circular(10),
                                      ),
                                    ),
                                    child: const Text(
                                      'SELECT ALL',
                                      style: TextStyle(
                                        color: Color(0xFF40F2FF),
                                        fontSize: 12.5,
                                        fontWeight: FontWeight.w600,
                                        letterSpacing: 1.4,
                                      ),
                                    ),
                                  ),
                                ),
                        ),
                      ],
                    ),
                    Padding(
                      padding: const EdgeInsets.only(top: 10, bottom: 22),
                      child: _buildAgeGateRegulatoryNotice(),
                    ),
                    _buildAgeGateInitializeButton(allSelected),
                  ],
                ),
              ),
            );
          },
        ),
      ],
    );
  }

  Widget _buildAgeGateCard({
    required int index,
    required Key cardKey,
    required String title,
    required String subtitle,
    required CustomPainter iconPainter,
  }) {
    final bool isSelected = _ageGateSelectedCards.contains(index);

    final Widget cardBody = Padding(
      padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 15),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.center,
        children: [
          Container(
            width: 48,
            height: 48,
            decoration: BoxDecoration(
              color: const Color(0xFF061218),
              borderRadius: BorderRadius.circular(12),
              border: Border.all(
                color: isSelected
                    ? const Color(0x3300E5FF)
                    : const Color(0xFF142834),
                width: 1.0,
              ),
            ),
            child: Padding(
              padding: const EdgeInsets.all(8),
              child: CustomPaint(
                painter: iconPainter,
                size: const Size(32, 32),
              ),
            ),
          ),
          const SizedBox(width: 14),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              mainAxisSize: MainAxisSize.min,
              children: [
                AnimatedDefaultTextStyle(
                  duration: const Duration(milliseconds: 240),
                  curve: Curves.easeOutCubic,
                  style: TextStyle(
                    color: isSelected
                        ? const Color(0xFFFFFFFF)
                        : const Color(0xFFA0B2C6),
                    fontSize: 17,
                    fontWeight: FontWeight.w500,
                    height: 1.25,
                  ),
                  child: Text(title),
                ),
                const SizedBox(height: 4),
                Text(
                  subtitle,
                  style: const TextStyle(
                    color: Color(0xFF73899E),
                    fontSize: 13.5,
                    fontWeight: FontWeight.w400,
                    height: 1.35,
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(width: 12),
          AnimatedContainer(
            duration: const Duration(milliseconds: 180),
            curve: Curves.easeOutCubic,
            width: 26,
            height: 26,
            decoration: BoxDecoration(
              shape: BoxShape.circle,
              color: isSelected
                  ? const Color(0x2600E5FF) // #00E5FF @ 15%
                  : Colors.transparent,
              border: Border.all(
                color: isSelected
                    ? const Color(0xFF00E5FF)
                    : const Color(0xFF1E2D3D),
                width: 1.5,
              ),
            ),
            child: Center(
              child: AnimatedScale(
                scale: isSelected ? 1.0 : 0.6,
                duration: const Duration(milliseconds: 180),
                curve: Curves.easeOutCubic,
                child: AnimatedOpacity(
                  opacity: isSelected ? 1.0 : 0.0,
                  duration: const Duration(milliseconds: 180),
                  curve: Curves.easeOutCubic,
                  child: const Icon(
                    Icons.check_rounded,
                    size: 16,
                    color: Color(0xFFB8FBFF),
                  ),
                ),
              ),
            ),
          ),
        ],
      ),
    );

    return Semantics(
      button: true,
      toggled: isSelected,
      label: title,
      child: GestureDetector(
        key: cardKey,
        behavior: HitTestBehavior.opaque,
        onTap: () {
          setState(() {
            if (isSelected) {
              _ageGateSelectedCards.remove(index);
            } else {
              _ageGateSelectedCards.add(index);
            }
          });
        },
        child: AnimatedContainer(
          duration: const Duration(milliseconds: 240),
          curve: Curves.easeOutCubic,
          decoration: BoxDecoration(
            borderRadius: BorderRadius.circular(16),
            border: Border.all(
              color: isSelected
                  ? const Color(0x9900E5FF) // #00E5FF @ 60%
                  : const Color(0xFF1E2D3D),
              width: isSelected ? 1.2 : 1.0,
            ),
            boxShadow: isSelected
                ? const [
                    BoxShadow(
                      color: Color(0x2E00E5FF), // #00E5FF @ 18%
                      blurRadius: 14,
                      spreadRadius: 0,
                    ),
                  ]
                : const [],
          ),
          child: ClipRRect(
            borderRadius: BorderRadius.circular(15),
            child: isSelected
                ? BackdropFilter(
                    filter: ImageFilter.blur(sigmaX: 16, sigmaY: 16),
                    child: DecoratedBox(
                      decoration: const BoxDecoration(
                        gradient: LinearGradient(
                          begin: Alignment.topLeft,
                          end: Alignment.bottomRight,
                          colors: [
                            Color(0xD90D222B), // #0D222B @ 85%
                            Color(0xE609131C), // #09131C @ 90%
                          ],
                        ),
                      ),
                      child: cardBody,
                    ),
                  )
                : ColoredBox(
                    color: const Color(0xBF0B111A), // #0B111A @ 75%
                    child: cardBody,
                  ),
          ),
        ),
      ),
    );
  }

  Widget _buildAgeGateRegulatoryNotice() {
    return const Padding(
      padding: EdgeInsets.symmetric(horizontal: 4),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: [
          Text(
            'REGULATORY & LIABILITY NOTICE',
            textAlign: TextAlign.center,
            style: TextStyle(
              color: Color(0xFF5E768D),
              fontSize: 10.5,
              fontWeight: FontWeight.w600,
              letterSpacing: 1.2,
              height: 1.3,
            ),
          ),
          SizedBox(height: 6),
          Text(
            'AEGIS provides AI-generated health insights for informational purposes only. Results are not a medical diagnosis or treatment recommendation and do not replace professional medical advice. In an emergency, contact emergency services.',
            textAlign: TextAlign.center,
            style: TextStyle(
              color: Color(0xFF5E768D),
              fontSize: 11.0,
              fontWeight: FontWeight.w400,
              height: 1.4,
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildAgeGateInitializeButton(bool allSelected) {
    return Semantics(
      button: true,
      enabled: allSelected,
      label: 'INITIALIZE PROTOCOL',
      child: GestureDetector(
        key: const Key('age_gate_initialize_button'),
        behavior: HitTestBehavior.opaque,
        onTap: allSelected
            ? () {
                context
                    .read<VaultService>()
                    .saveAnamnesis('age_confirmation', 'Confirmed');
                _nextPage();
              }
            : null,
        child: Container(
          height: 56,
          decoration: BoxDecoration(
            borderRadius: BorderRadius.circular(28),
            color: allSelected ? null : const Color(0xFF1E2D3D),
            gradient: allSelected
                ? const LinearGradient(
                    begin: Alignment.topLeft,
                    end: Alignment.bottomRight,
                    colors: [
                      Color(0xFF26F0FF),
                      Color(0xFF00C4E0),
                    ],
                  )
                : null,
            boxShadow: allSelected
                ? const [
                    BoxShadow(
                      color: Color(0x5900E5FF), // #00E5FF @ 35% opacity
                      blurRadius: 16,
                      spreadRadius: 1,
                      offset: Offset.zero,
                    ),
                    BoxShadow(
                      color: Color(0x2E00E5FF), // #00E5FF @ 18% opacity
                      blurRadius: 30,
                      spreadRadius: 0,
                      offset: Offset(0, 3),
                    ),
                  ]
                : const [],
          ),
          child: Center(
            child: Text(
              'INITIALIZE PROTOCOL',
              style: TextStyle(
                color: allSelected
                    ? const Color(0xFF041016)
                    : const Color(0xFF7E92A6),
                fontSize: 15,
                fontWeight: FontWeight.w700,
                letterSpacing: 1.5,
              ),
            ),
          ),
        ),
      ),
    );
  }

  void _cancelPendingScrollCallbacks() {
    _scrollSequence++;
    _scrollMidFlightTimer?.cancel();
    _scrollMidFlightTimer = null;
    _scrollSettleTimer?.cancel();
    _scrollSettleTimer = null;
  }

  void _anchorCollapsedCardPostFrame(GlobalKey targetKey) {
    _cancelPendingScrollCallbacks();
    final int seq = _scrollSequence;
    final int pageAtStart = _currentPage;

    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted ||
          _isScreenDisposed ||
          seq != _scrollSequence ||
          _currentPage != pageAtStart) {
        return;
      }
      _ensureCollapsedCardHeaderVisible(targetKey);
    });
  }

  void _ensureCollapsedCardHeaderVisible(GlobalKey targetKey) {
    BuildContext? headerContext;
    final state = targetKey.currentState;
    if (state is AnamnesisObsidianMatryoshkaCardState) {
      headerContext = state.headerContext;
    }
    headerContext ??= targetKey.currentContext;
    if (headerContext == null || !headerContext.mounted) return;

    final scrollable = Scrollable.maybeOf(headerContext);
    final renderObject = headerContext.findRenderObject();
    if (scrollable == null || renderObject == null || !renderObject.attached) {
      return;
    }
    final viewport = RenderAbstractViewport.maybeOf(renderObject);
    if (viewport == null) return;

    final position = scrollable.position;
    final double viewportHeight = position.viewportDimension;
    if (viewportHeight <= 0) return;

    final double currentPixels = position.pixels;
    final double offsetToTop =
        viewport.getOffsetToReveal(renderObject, 0.0).offset;
    final double headerHeight =
        renderObject is RenderBox && renderObject.hasSize
            ? renderObject.size.height
            : renderObject.semanticBounds.height;
    final double currentTopInViewport = offsetToTop - currentPixels;
    final double currentBottomInViewport = currentTopInViewport + headerHeight;

    // Synchronously return the viewport to the collapsed parent card header
    // over the 220ms AnimatedSize collapse when the header scrolled above the
    // upper reading zone or is clipped at the bottom.
    if (currentTopInViewport < viewportHeight * 0.16 ||
        currentBottomInViewport > viewportHeight - 24.0) {
      Scrollable.ensureVisible(
        headerContext,
        duration: const Duration(milliseconds: 220),
        curve: Curves.easeOutCubic,
        alignment: 0.18,
      );
    }
  }

  void _scrollToBioFieldPostFrame(GlobalKey targetKey) {
    _cancelPendingScrollCallbacks();
    final int seq = _scrollSequence;
    final int pageAtStart = _currentPage;
    double? lastAnimatedTarget;

    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted ||
          _isScreenDisposed ||
          seq != _scrollSequence ||
          _currentPage != pageAtStart) {
        return;
      }
      lastAnimatedTarget = _ensureBioFieldVisible(
        targetKey,
        duration: const Duration(milliseconds: 280),
        isInitialErrorTrigger: true,
      );
    });

    _scrollMidFlightTimer = Timer(const Duration(milliseconds: 115), () {
      if (!mounted ||
          _isScreenDisposed ||
          seq != _scrollSequence ||
          _currentPage != pageAtStart) {
        return;
      }
      lastAnimatedTarget = _ensureBioFieldVisible(
        targetKey,
        duration: const Duration(milliseconds: 185),
        previousTargetOffset: lastAnimatedTarget,
      );
    });

    _scrollSettleTimer = Timer(const Duration(milliseconds: 230), () {
      if (!mounted ||
          _isScreenDisposed ||
          seq != _scrollSequence ||
          _currentPage != pageAtStart) {
        return;
      }
      _ensureBioFieldVisible(
        targetKey,
        duration: const Duration(milliseconds: 140),
        previousTargetOffset: lastAnimatedTarget,
      );
    });
  }

  double? _ensureBioFieldVisible(
    GlobalKey targetKey, {
    Duration duration = const Duration(milliseconds: 280),
    double? previousTargetOffset,
    bool isInitialErrorTrigger = false,
  }) {
    final targetContext = targetKey.currentContext;
    if (targetContext == null || !targetContext.mounted) {
      return previousTargetOffset;
    }
    final scrollable = Scrollable.maybeOf(targetContext);
    final renderObject = targetContext.findRenderObject();
    if (scrollable == null || renderObject == null || !renderObject.attached) {
      return previousTargetOffset;
    }
    final viewport = RenderAbstractViewport.maybeOf(renderObject);
    if (viewport == null) return previousTargetOffset;

    final position = scrollable.position;
    final double viewportHeight = position.viewportDimension;
    if (viewportHeight <= 0) return previousTargetOffset;

    final double currentPixels = position.pixels;
    final double offsetToTop =
        viewport.getOffsetToReveal(renderObject, 0.0).offset;
    final double cardHeight =
        renderObject is RenderBox && renderObject.hasSize
            ? renderObject.size.height
            : renderObject.semanticBounds.height;
    // Account for the ~44px inline error badge starting its 200ms AnimatedSize expansion on Frame 1.
    final double projectedCardHeight = isInitialErrorTrigger
        ? math.max(cardHeight, 120.0) + 44.0
        : math.max(cardHeight, 120.0);

    // For tall cards (or cards with tall expanded nested subpanels), anchor by
    // the top header/error badge (~24px below viewport top) rather than the middle
    // of the tall section so the error badge never ends up above the screen.
    final bool isTallCard = projectedCardHeight >= viewportHeight * 0.72;
    final double topMargin = isTallCard
        ? math.min(24.0, viewportHeight * 0.07)
        : (0.18 * (viewportHeight - projectedCardHeight))
            .clamp(24.0, math.min(88.0, viewportHeight * 0.20));

    final double desiredOffset = (offsetToTop - topMargin)
        .clamp(position.minScrollExtent, position.maxScrollExtent);

    final double currentTopInViewport = offsetToTop - currentPixels;
    final double projectedBottomInViewport =
        currentTopInViewport + projectedCardHeight;

    final double maxComfortableTop =
        math.max(160.0, math.min(200.0, viewportHeight * 0.28));
    final bool topOutOfZone = currentTopInViewport < 16.0 ||
        currentTopInViewport > maxComfortableTop;
    final bool bottomOutOfZone = !isTallCard &&
        projectedBottomInViewport > viewportHeight - 32.0;

    if (!topOutOfZone && !bottomOutOfZone) {
      return previousTargetOffset ?? currentPixels;
    }

    if (previousTargetOffset != null &&
        (desiredOffset - previousTargetOffset).abs() <= 8.0) {
      return previousTargetOffset;
    }

    if ((desiredOffset - currentPixels).abs() > 1.0) {
      position.animateTo(
        desiredOffset,
        duration: duration,
        curve: Curves.easeOutCubic,
      );
    }
    return desiredOffset;
  }

  void _clearBioInlineErrors() {
    _bioGenderError = null;
    _bioAgeError = null;
    _bioPregnancyError = null;
    _bioPregnancyTrimesterError = null;
    _bioPregnancyWeeksError = null;
    _bioBreastfeedingError = null;
  }

  String? _validateBioAgeError() {
    final String ageInput = _customInputController.text.trim();
    if (ageInput.isEmpty) {
      return AegisAnamnesisValidationLabels.enterValue;
    }
    final num? ageNum = num.tryParse(ageInput.replaceAll(',', '.'));
    if (ageNum == null ||
        ageNum != ageNum.toInt() ||
        ageNum < 18 ||
        ageNum > 120) {
      return 'Age must be an integer between 18 and 120 years';
    }
    final int age = ageNum.toInt();
    if (age >= 100 && age <= 120 && !_ageConfirmedUnusual) {
      return 'Please verify age $age below';
    }
    return null;
  }

  String? _validateBioPregnancyWeeksError() {
    if (_selectedGender != 'f' ||
        (_pregnancyStatus != 'Yes' && _pregnancyStatus != 'possible')) {
      return null;
    }
    final String raw = _pregnancyWeeksController.text.trim();
    if (raw.isEmpty) return null;
    final num? w = num.tryParse(raw.replaceAll(',', '.'));
    if (w == null || w < 1 || w > 45) {
      return 'Pregnancy duration must be 1–45 weeks';
    }
    if (_pregnancyTrimester == '1st trimester' && w > 13) {
      return 'Entered weeks ($w) do not match the 1st trimester (up to 13w 6d)';
    }
    if (_pregnancyTrimester == '2nd trimester' && (w < 14 || w > 27)) {
      return 'Entered weeks ($w) do not match the 2nd trimester (14–27w 6d)';
    }
    if (_pregnancyTrimester == '3rd trimester' && w < 28) {
      return 'Entered weeks ($w) do not match the 3rd trimester (28w+)';
    }
    return null;
  }

  void _triggerBioInlineError({
    required GlobalKey targetKey,
    required VoidCallback applyError,
  }) {
    _clearError(immediate: true);
    setState(() {
      _clearBioInlineErrors();
      applyError();
    });
    HapticFeedback.lightImpact();
    _scrollToBioFieldPostFrame(targetKey);
  }

  void _handleBioProfileNext() {
    final vault = context.read<VaultService>();
    FocusScope.of(context).unfocus();

    if (_selectedGender == null) {
      _triggerBioInlineError(
        targetKey: _bioGenderKey,
        applyError: () {
          _bioGenderError = AegisAnamnesisValidationLabels.selectOption;
        },
      );
      return;
    }

    final String? ageError = _validateBioAgeError();
    if (ageError != null) {
      _triggerBioInlineError(
        targetKey: _bioAgeKey,
        applyError: () {
          _bioAgeError = ageError;
        },
      );
      return;
    }

    if (_selectedGender == 'f') {
      if (_pregnancyStatus == null) {
        _triggerBioInlineError(
          targetKey: _bioPregnancyKey,
          applyError: () {
            _bioPregnancyError = AegisAnamnesisValidationLabels.selectOption;
          },
        );
        return;
      }
      if (_pregnancyStatus == 'Yes' || _pregnancyStatus == 'possible') {
        if (_pregnancyTrimester == null) {
          _triggerBioInlineError(
            targetKey: _bioPregnancyTrimesterKey,
            applyError: () {
              _bioPregnancyTrimesterError =
                  AegisAnamnesisValidationLabels.selectOption;
            },
          );
          return;
        }
        final String? weeksError = _validateBioPregnancyWeeksError();
        if (weeksError != null) {
          _triggerBioInlineError(
            targetKey: _bioPregnancyWeeksKey,
            applyError: () {
              _bioPregnancyWeeksError = weeksError;
            },
          );
          return;
        }
      }
      if (_breastfeedingStatus == null) {
        _triggerBioInlineError(
          targetKey: _bioBreastfeedingKey,
          applyError: () {
            _bioBreastfeedingError = AegisAnamnesisValidationLabels.selectOption;
          },
        );
        return;
      }
    }

    setState(_clearBioInlineErrors);
    _clearError();

    final int age =
        num.parse(_customInputController.text.replaceAll(',', '.').trim())
            .toInt();

    vault.saveAnamnesis('gender', _selectedGender == 'm' ? 'Male' : 'Female');
    vault.saveAnamnesis('age', age.toString());
    if (_ageConfirmedUnusual) {
      vault.saveAnamnesis('age_confirmed_unusual', true);
    } else {
      vault.removeAnamnesisKeys(['age_confirmed_unusual']);
    }
    if (_selectedGender == 'f') {
      vault.saveAnamnesis('pregnancy_status', _pregnancyStatus);
      if ((_pregnancyStatus == 'Yes' || _pregnancyStatus == 'possible') &&
          _pregnancyTrimester != null) {
        vault.saveAnamnesis('pregnancy_trimester', _pregnancyTrimester);
      } else {
        vault.removeAnamnesisKeys(['pregnancy_trimester']);
      }
      if ((_pregnancyStatus == 'Yes' || _pregnancyStatus == 'possible') &&
          _pregnancyWeeksController.text.trim().isNotEmpty) {
        vault.saveAnamnesis(
          'pregnancy_weeks',
          num.parse(
            _pregnancyWeeksController.text.replaceAll(',', '.').trim(),
          ),
        );
      } else {
        vault.removeAnamnesisKeys(['pregnancy_weeks']);
      }
      vault.saveAnamnesis('breastfeeding_status', _breastfeedingStatus);
    } else {
      vault.removeAnamnesisKeys([
        'pregnancy_status',
        'pregnancy_trimester',
        'pregnancy_weeks',
        'breastfeeding_status',
      ]);
    }

    if (vault.isReturningCycleBannerEligible) {
      setState(() {
        _bannerDismissed = true;
      });
      unawaited(vault.dismissReturningCycleBanner(syncToServer: false));
    }

    _nextPage();
  }

  void _handleReturningBannerEdit() {
    try {
      HapticFeedback.selectionClick();
    } catch (_) {}
    FocusScope.of(context).unfocus();
    if (_bannerDismissed) return;
    setState(() {
      _bannerDismissed = true;
    });
    final vault = context.read<VaultService>();
    AegisApiClient? apiClient;
    AuthSessionManager? auth;
    try {
      apiClient = Provider.of<AegisApiClient>(context, listen: false);
    } catch (_) {}
    try {
      auth = Provider.of<AuthSessionManager>(context, listen: false);
    } catch (_) {}
    unawaited(
      vault.dismissReturningCycleBanner(
        apiClient: apiClient,
        authSessionManager: auth,
        syncToServer: true,
      ),
    );
  }

  Future<void> _handleReturningBannerKeep() async {
    try {
      HapticFeedback.selectionClick();
    } catch (_) {}
    FocusScope.of(context).unfocus();
    if (_isSubmitting || _isKeepingPreviousAnamnesis || _hasNavigatedAfterSubmit) {
      return;
    }

    final vault = context.read<VaultService>();

    // Validate STEP 01 fields first so any in-place STEP 01 edit is persisted & validated.
    final bool bioValid = _selectedGender != null &&
        _validateBioAgeError() == null &&
        (_selectedGender != 'f' ||
            (_pregnancyStatus != null &&
                _breastfeedingStatus != null &&
                ((_pregnancyStatus != 'Yes' && _pregnancyStatus != 'possible') ||
                    (_pregnancyTrimester != null &&
                        _validateBioPregnancyWeeksError() == null))));
    if (bioValid) {
      final int age =
          num.parse(_customInputController.text.replaceAll(',', '.').trim())
              .toInt();
      vault.saveAnamnesis('gender', _selectedGender == 'm' ? 'Male' : 'Female');
      vault.saveAnamnesis('age', age.toString());
      if (age >= 100) {
        vault.saveAnamnesis('age_confirmed_unusual', true);
      } else {
        vault.removeAnamnesisKeys(['age_confirmed_unusual']);
      }
      if (_selectedGender == 'f') {
        vault.saveAnamnesis('pregnancy_status', _pregnancyStatus);
        if ((_pregnancyStatus == 'Yes' || _pregnancyStatus == 'possible') &&
            _pregnancyTrimester != null) {
          vault.saveAnamnesis('pregnancy_trimester', _pregnancyTrimester);
        } else {
          vault.removeAnamnesisKeys(['pregnancy_trimester']);
        }
        if ((_pregnancyStatus == 'Yes' || _pregnancyStatus == 'possible') &&
            _pregnancyWeeksController.text.trim().isNotEmpty) {
          vault.saveAnamnesis(
            'pregnancy_weeks',
            num.parse(
              _pregnancyWeeksController.text.replaceAll(',', '.').trim(),
            ),
          );
        } else {
          vault.removeAnamnesisKeys(['pregnancy_weeks']);
        }
        vault.saveAnamnesis('breastfeeding_status', _breastfeedingStatus);
      } else {
        vault.removeAnamnesisKeys([
          'pregnancy_status',
          'pregnancy_trimester',
          'pregnancy_weeks',
          'breastfeeding_status',
        ]);
      }
    }

    // Validate ALL mandatory fields across all 16 cards (never bypass validation).
    if (!bioValid || vault.buildAnamnesisAnswers() == null) {
      setState(() {
        _bannerDismissed = true;
      });
      AegisApiClient? apiClient;
      AuthSessionManager? auth;
      try {
        apiClient = Provider.of<AegisApiClient>(context, listen: false);
      } catch (_) {}
      try {
        auth = Provider.of<AuthSessionManager>(context, listen: false);
      } catch (_) {}
      unawaited(
        vault.dismissReturningCycleBanner(
          apiClient: apiClient,
          authSessionManager: auth,
          syncToServer: true,
        ),
      );
      _showError(
        'Some required anamnesis fields need review before continuing. Please check your prefilled answers below.',
      );
      return;
    }

    AuthSessionManager? auth;
    AegisApiClient? apiClient;
    try {
      auth = Provider.of<AuthSessionManager?>(context, listen: false);
    } catch (_) {}
    try {
      apiClient = Provider.of<AegisApiClient?>(context, listen: false);
    } catch (_) {}

    if (auth == null || !auth.isAuthenticated) {
      _showError(
        'Session expired or device not paired. Please re-authenticate to continue.',
      );
      return;
    }
    if (apiClient == null) {
      _showError('API client unavailable. Draft saved securely.');
      return;
    }

    final String? capturedPatientId = vault.activePatientId;
    final int capturedEpoch = vault.sessionEpoch;
    _clearError(immediate: true);
    setState(() {
      _isSubmitting = true;
      _isKeepingPreviousAnamnesis = true;
      _m1RecoveryNoticeMessage = null;
    });

    AnamnesisSyncResult? syncResult;
    Object? syncError;
    try {
      await AegisShutters.transition<void>(
        context,
        onClosed: () async {
          try {
            await vault.flushPendingWrites(patientId: capturedPatientId);
            if (_isScreenDisposed ||
                vault.activePatientId != capturedPatientId ||
                vault.sessionEpoch != capturedEpoch) {
              return;
            }
            syncResult = await vault.syncAnamnesisToServer(
              apiClient: apiClient!,
              authSessionManager: auth,
              shouldContinuePolling: () =>
                  !_isScreenDisposed &&
                  vault.activePatientId == capturedPatientId &&
                  vault.sessionEpoch == capturedEpoch,
            );
            if (syncResult != null &&
                syncResult!.isSuccess &&
                vault.activePatientId == capturedPatientId &&
                vault.sessionEpoch == capturedEpoch) {
              await vault.dismissReturningCycleBanner(syncToServer: false);
              if (!_hasNavigatedAfterSubmit) {
                _hasNavigatedAfterSubmit = true;
                widget.onM1Completed?.call();
                if (!widget.managedByRootGate && mounted) {
                  Navigator.of(context).pushReplacement(
                    PageRouteBuilder<void>(
                      transitionDuration: Duration.zero,
                      reverseTransitionDuration: Duration.zero,
                      pageBuilder: (_, _, _) =>
                          const SmartWatchImportScreen(),
                    ),
                  );
                }
              }
            }
          } catch (e) {
            syncError = e;
          }
        },
      );

      if (!mounted ||
          _isScreenDisposed ||
          vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch) {
        return;
      }

      if (syncError != null) {
        _showError(
          'Error: $syncError. Draft saved securely. Please retry.',
        );
      } else if (syncResult != null && !syncResult!.isSuccess) {
        final AnamnesisSyncResult res = syncResult!;
        if (res.status == AnamnesisSyncStatus.inFlight ||
            res.status == AnamnesisSyncStatus.uncertain) {
          _clearError(immediate: true);
          setState(() {
            _m1RecoveryNoticeMessage = res.errorMessage ??
                'Server is still analyzing your anamnesis. Your submission is saved safely.';
          });
        } else if (res.status == AnamnesisSyncStatus.offline) {
          _showError(
            'Connection timeout or network failure. Draft saved securely. Tap Keep to retry.',
          );
        } else if (res.status == AnamnesisSyncStatus.insufficientScopes) {
          _showError(
            "Access denied: session lacks 'cascade:intake' scope. Please re-pair device.",
          );
        } else if (res.status == AnamnesisSyncStatus.unauthorized) {
          _showError(
            'Session expired or device not paired. Please re-authenticate.',
          );
        } else {
          _showError(
            res.errorMessage ?? 'Synchronization failed. Draft saved securely.',
          );
        }
      }
    } finally {
      if (mounted) {
        setState(() {
          _isSubmitting = false;
          _isKeepingPreviousAnamnesis = false;
        });
      }
    }
  }

  Widget _stepBioProfile() {
    final vault = context.watch<VaultService>();
    final bool isReturningCycle = vault.isReturningCycleBannerEligible;
    if (isReturningCycle && !_bannerDismissed) {
      _hasShownReturningBannerOnCycle = true;
    }
    final bool showReturningBanner =
        _currentPage == 1 && isReturningCycle && !_bannerDismissed;
    final bool mountReturningBannerSlot =
        _currentPage == 1 && (showReturningBanner || _hasShownReturningBannerOnCycle);
    final isUnusualAge = () {
      final val = num.tryParse(_customInputController.text.replaceAll(',', '.').trim());
      return val != null && val >= 100 && val <= 120;
    }();

    return AnamnesisObsidianStepContainer(
      title: 'Biological Profile',
      subtitle:
          '«Where shall we start? Gender and age determine your baseline health metrics.»',
      headerBannerVisible: showReturningBanner,
      headerBanner: mountReturningBannerSlot
          ? ReturningCycleBanner(
              visible: showReturningBanner,
              isBusy: _isSubmitting || _isKeepingPreviousAnamnesis,
              onKeepAndSkip: _handleReturningBannerKeep,
              onEdit: _handleReturningBannerEdit,
            )
          : null,
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('bio_profile_next_button'),
        label: 'NEXT',
        onPressed: _handleBioProfileNext,
      ),
      children: [
        AnamnesisSectionCard(
          key: _bioGenderKey,
          title: 'Biological sex',
          hasError: _bioGenderError != null,
          errorText: _bioGenderError,
          errorBadgeKey: const Key('bio_profile_gender_error_badge'),
          child: Row(
            children: [
              Expanded(
                child: AnamnesisObsidianOptionCard(
                  cardKey: const Key('bio_profile_gender_male'),
                  label: 'Male',
                  leadingIcon: Icons.male_rounded,
                  isSelected: _selectedGender == 'm',
                  compact: true,
                  onTap: () {
                    setState(() {
                      _selectedGender = 'm';
                      _bioGenderError = null;
                      _pregnancyStatus = null;
                      _bioPregnancyError = null;
                      _pregnancyTrimester = null;
                      _bioPregnancyTrimesterError = null;
                      _pregnancyWeeksController.clear();
                      _bioPregnancyWeeksError = null;
                      _breastfeedingStatus = null;
                      _bioBreastfeedingError = null;
                    });
                    vault.removeAnamnesisKeys([
                      'pregnancy_status',
                      'pregnancy_trimester',
                      'pregnancy_weeks',
                      'breastfeeding_status',
                    ]);
                  },
                ),
              ),
              const SizedBox(width: 10),
              Expanded(
                child: AnamnesisObsidianOptionCard(
                  cardKey: const Key('bio_profile_gender_female'),
                  label: 'Female',
                  leadingIcon: Icons.female_rounded,
                  isSelected: _selectedGender == 'f',
                  compact: true,
                  onTap: () {
                    setState(() {
                      _selectedGender = 'f';
                      _bioGenderError = null;
                    });
                  },
                ),
              ),
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _bioAgeKey,
          hasError: _bioAgeError != null,
          errorText: _bioAgeError,
          errorBadgeKey: const Key('bio_profile_age_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              AnamnesisObsidianInputWell(
                key: const Key('bio_profile_age_input'),
                controller: _customInputController,
                caption: 'AGE (18–99)',
                hintText: 'Age (18-99)',
                autofocus: false,
                keyboardType: const TextInputType.numberWithOptions(decimal: true),
                hasError: _bioAgeError != null,
                onChanged: (_) {
                  setState(() {
                    _ageConfirmedUnusual = false;
                    if (_bioAgeError != null) {
                      _bioAgeError = _validateBioAgeError();
                    }
                  });
                },
              ),
              if (isUnusualAge && !_ageConfirmedUnusual) ...[
                const SizedBox(height: 14),
                Container(
                  padding: const EdgeInsets.all(14),
                  decoration: BoxDecoration(
                    color: AegisAnamnesisTokens.warningBg,
                    borderRadius: BorderRadius.circular(14),
                    border: Border.all(
                      color: AegisAnamnesisTokens.warningBorder,
                      width: 1.0,
                    ),
                  ),
                  child: Column(
                    children: [
                      Text(
                        'You entered age: ${_customInputController.text.trim()}. Please verify this is accurate.',
                        textAlign: TextAlign.center,
                        style: const TextStyle(
                          color: AegisAnamnesisTokens.warningText,
                          fontSize: 13.5,
                          height: 1.35,
                        ),
                      ),
                      const SizedBox(height: 10),
                      OutlinedButton(
                        style: OutlinedButton.styleFrom(
                          side: const BorderSide(
                            color: AegisAnamnesisTokens.warningBorder,
                          ),
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(10),
                          ),
                        ),
                        onPressed: () {
                          setState(() {
                            _ageConfirmedUnusual = true;
                            if (_bioAgeError != null) {
                              _bioAgeError = _validateBioAgeError();
                            }
                          });
                        },
                        child: const Text(
                          'Confirm age',
                          style: TextStyle(
                            color: AegisAnamnesisTokens.warningText,
                            fontWeight: FontWeight.w600,
                          ),
                        ),
                      ),
                    ],
                  ),
                ),
              ],
            ],
          ),
        ),
        if (_selectedGender == 'f') ...[
          const SizedBox(height: 16),
          AnamnesisSectionCard(
            key: _bioPregnancyKey,
            title: 'Are you currently pregnant?',
            hasError: _bioPregnancyError != null,
            errorText: _bioPregnancyError,
            errorBadgeKey: const Key('bio_profile_pregnancy_error_badge'),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                AnamnesisObsidianOptionCard(
                  label: 'Yes',
                  isSelected: _pregnancyStatus == 'Yes',
                  onTap: () => setState(() {
                    _pregnancyStatus = 'Yes';
                    _bioPregnancyError = null;
                  }),
                ),
                const SizedBox(height: 10),
                AnamnesisObsidianOptionCard(
                  label: 'Possibly, but not confirmed',
                  isSelected: _pregnancyStatus == 'possible',
                  onTap: () => setState(() {
                    _pregnancyStatus = 'possible';
                    _bioPregnancyError = null;
                  }),
                ),
                const SizedBox(height: 10),
                AnamnesisObsidianOptionCard(
                  label: 'No',
                  isSelected: _pregnancyStatus == 'No',
                  onTap: () {
                    setState(() {
                      _pregnancyStatus = 'No';
                      _bioPregnancyError = null;
                      _pregnancyTrimester = null;
                      _bioPregnancyTrimesterError = null;
                      _pregnancyWeeksController.clear();
                      _bioPregnancyWeeksError = null;
                    });
                    vault.removeAnamnesisKeys([
                      'pregnancy_trimester',
                      'pregnancy_weeks',
                    ]);
                  },
                ),
                const SizedBox(height: 10),
                AnamnesisObsidianOptionCard(
                  label: 'Prefer not to answer',
                  isSelected: _pregnancyStatus == 'prefer_not_to_say',
                  onTap: () {
                    setState(() {
                      _pregnancyStatus = 'prefer_not_to_say';
                      _bioPregnancyError = null;
                      _pregnancyTrimester = null;
                      _bioPregnancyTrimesterError = null;
                      _pregnancyWeeksController.clear();
                      _bioPregnancyWeeksError = null;
                    });
                    vault.removeAnamnesisKeys([
                      'pregnancy_trimester',
                      'pregnancy_weeks',
                    ]);
                  },
                ),
                if (_pregnancyStatus == 'Yes' ||
                    _pregnancyStatus == 'possible') ...[
                  const SizedBox(height: 16),
                  AnamnesisInlineValidationBox(
                    key: _bioPregnancyTrimesterKey,
                    title: 'Pregnancy trimester:',
                    hasError: _bioPregnancyTrimesterError != null,
                    errorText: _bioPregnancyTrimesterError,
                    errorBadgeKey:
                        const Key('bio_profile_trimester_error_badge'),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.stretch,
                      children: [
                        AnamnesisObsidianOptionCard(
                          label: '1st trimester (up to 13 weeks 6 days)',
                          isSelected: _pregnancyTrimester == '1st trimester',
                          compact: true,
                          onTap: () => setState(() {
                            _pregnancyTrimester = '1st trimester';
                            _bioPregnancyTrimesterError = null;
                            if (_bioPregnancyWeeksError != null) {
                              _bioPregnancyWeeksError =
                                  _validateBioPregnancyWeeksError();
                            }
                          }),
                        ),
                        const SizedBox(height: 10),
                        AnamnesisObsidianOptionCard(
                          label: '2nd trimester (14–27 weeks 6 days)',
                          isSelected: _pregnancyTrimester == '2nd trimester',
                          compact: true,
                          onTap: () => setState(() {
                            _pregnancyTrimester = '2nd trimester';
                            _bioPregnancyTrimesterError = null;
                            if (_bioPregnancyWeeksError != null) {
                              _bioPregnancyWeeksError =
                                  _validateBioPregnancyWeeksError();
                            }
                          }),
                        ),
                        const SizedBox(height: 10),
                        AnamnesisObsidianOptionCard(
                          label: '3rd trimester (28 weeks or more)',
                          isSelected: _pregnancyTrimester == '3rd trimester',
                          compact: true,
                          onTap: () => setState(() {
                            _pregnancyTrimester = '3rd trimester';
                            _bioPregnancyTrimesterError = null;
                            if (_bioPregnancyWeeksError != null) {
                              _bioPregnancyWeeksError =
                                  _validateBioPregnancyWeeksError();
                            }
                          }),
                        ),
                        const SizedBox(height: 10),
                        AnamnesisObsidianOptionCard(
                          label: 'Not sure',
                          isSelected: _pregnancyTrimester == 'Unknown',
                          compact: true,
                          onTap: () => setState(() {
                            _pregnancyTrimester = 'Unknown';
                            _bioPregnancyTrimesterError = null;
                            if (_bioPregnancyWeeksError != null) {
                              _bioPregnancyWeeksError =
                                  _validateBioPregnancyWeeksError();
                            }
                          }),
                        ),
                      ],
                    ),
                  ),
                  const SizedBox(height: 14),
                  AnamnesisInlineValidationBox(
                    key: _bioPregnancyWeeksKey,
                    hasError: _bioPregnancyWeeksError != null,
                    errorText: _bioPregnancyWeeksError,
                    errorBadgeKey:
                        const Key('bio_profile_pregnancy_weeks_error_badge'),
                    child: AnamnesisObsidianInputWell(
                      key: const Key('bio_profile_pregnancy_weeks_input'),
                      controller: _pregnancyWeeksController,
                      caption: 'PREGNANCY DURATION (OPTIONAL)',
                      hintText: 'Pregnancy duration (weeks, 1–45, optional)',
                      keyboardType:
                          const TextInputType.numberWithOptions(decimal: true),
                      hasError: _bioPregnancyWeeksError != null,
                      onChanged: (_) {
                        if (_bioPregnancyWeeksError != null) {
                          setState(() {
                            _bioPregnancyWeeksError =
                                _validateBioPregnancyWeeksError();
                          });
                        }
                      },
                    ),
                  ),
                ],
              ],
            ),
          ),
          const SizedBox(height: 16),
          AnamnesisSectionCard(
            key: _bioBreastfeedingKey,
            title: 'Are you currently breastfeeding?',
            hasError: _bioBreastfeedingError != null,
            errorText: _bioBreastfeedingError,
            errorBadgeKey: const Key('bio_profile_breastfeeding_error_badge'),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                AnamnesisObsidianOptionCard(
                  label: 'Yes',
                  isSelected: _breastfeedingStatus == 'Yes',
                  onTap: () => setState(() {
                    _breastfeedingStatus = 'Yes';
                    _bioBreastfeedingError = null;
                  }),
                ),
                const SizedBox(height: 10),
                AnamnesisObsidianOptionCard(
                  label: 'No',
                  isSelected: _breastfeedingStatus == 'No',
                  onTap: () => setState(() {
                    _breastfeedingStatus = 'No';
                    _bioBreastfeedingError = null;
                  }),
                ),
                const SizedBox(height: 10),
                AnamnesisObsidianOptionCard(
                  label: 'Prefer not to answer',
                  isSelected: _breastfeedingStatus == 'Prefer not to say',
                  onTap: () => setState(() {
                    _breastfeedingStatus = 'Prefer not to say';
                    _bioBreastfeedingError = null;
                  }),
                ),
              ],
            ),
          ),
        ],
      ],
    );
  }

  void _clearStage2InlineErrors() {
    _dimHeightError = null;
    _dimWeightError = null;
    _dimWeightChangeStatusError = null;
    _dimWeightChangeAmountError = null;
    _dimWeightChangeIntentionalError = null;
    _nicProductsError = null;
    _nicTenureErrorProd = null;
    _nicTenureError = null;
    _nicFreqError = null;
    _nicCigarettesPerDayError = null;
    _nicQuitError = null;
    _alcTypesError = null;
    _alcVolumeErrorType = null;
    _alcVolumeError = null;
    _specTypesError = null;
    _specLastUseError = null;
    _sleepDurationError = null;
    _sleepQualityError = null;
    _sleepSymptomsError = null;
    _sleepScheduleError = null;
  }

  void _triggerStage2InlineError({
    required GlobalKey targetKey,
    required VoidCallback applyError,
  }) {
    _clearError(immediate: true);
    setState(() {
      _clearStage2InlineErrors();
      applyError();
    });
    HapticFeedback.lightImpact();
    _scrollToBioFieldPostFrame(targetKey);
  }

  void _clearStage3InlineErrors() {
    _dietTypeError = null;
    _dietCustomError = null;
    _dietExcludedError = null;
    _dietMealsError = null;
    _dietSnacksError = null;
    _dietStaplesError = null;
    _dietOccasionalError = null;
    _drinksVolumeError = null;
    _drinksTypesError = null;
    _drinksCoffeeError = null;
    _giSymptomsError = null;
    _workActivityError = null;
    _workScheduleError = null;
    _workStressError = null;
    _sportLevelError = null;
    _sportDaysError = null;
    _sportDurationError = null;
    _sportTypesError = null;
    _sportOtherError = null;
  }

  void _triggerStage3InlineError({
    required GlobalKey targetKey,
    required VoidCallback applyError,
  }) {
    _clearError(immediate: true);
    setState(() {
      _clearStage3InlineErrors();
      applyError();
    });
    HapticFeedback.lightImpact();
    _scrollToBioFieldPostFrame(targetKey);
  }

  void _clearStage4InlineErrors() {
    _chronicError = null;
    _recentError = null;
    _infectiousStatusError = null;
    _infectiousDiagnosedError = null;
    _familyStatusError = null;
    _familyRelativesError = null;
    _medsStatusError = null;
    _medsCategoriesError = null;
  }

  void _triggerStage4InlineError({
    required GlobalKey targetKey,
    required VoidCallback applyError,
  }) {
    _clearError(immediate: true);
    setState(() {
      _clearStage4InlineErrors();
      applyError();
    });
    HapticFeedback.lightImpact();
    _scrollToBioFieldPostFrame(targetKey);
  }

  Widget _buildObsidianUnusualWarningCard({
    required String message,
    required String buttonLabel,
    required VoidCallback onConfirm,
  }) {
    return Container(
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: AegisAnamnesisTokens.warningBg,
        borderRadius: BorderRadius.circular(14),
        border: Border.all(
          color: AegisAnamnesisTokens.warningBorder,
          width: 1.0,
        ),
      ),
      child: Column(
        children: [
          Text(
            message,
            textAlign: TextAlign.center,
            style: const TextStyle(
              color: AegisAnamnesisTokens.warningText,
              fontSize: 13.5,
              height: 1.35,
            ),
          ),
          const SizedBox(height: 10),
          OutlinedButton(
            style: OutlinedButton.styleFrom(
              side: const BorderSide(
                color: AegisAnamnesisTokens.warningBorder,
              ),
              shape: RoundedRectangleBorder(
                borderRadius: BorderRadius.circular(10),
              ),
            ),
            onPressed: onConfirm,
            child: Text(
              buttonLabel,
              style: const TextStyle(
                color: AegisAnamnesisTokens.warningText,
                fontWeight: FontWeight.w600,
              ),
            ),
          ),
        ],
      ),
    );
  }

  String? _validateDimHeightError() {
    final String hInput = hController.text.trim();
    if (hInput.isEmpty) {
      return AegisAnamnesisValidationLabels.enterValue;
    }
    final num? height = num.tryParse(hInput.replaceAll(',', '.'));
    if (height == null || height < 50 || height > 260) {
      return 'Please enter a valid height (50-260 cm)';
    }
    if (((height >= 50 && height < 100) || (height > 220 && height <= 260)) &&
        !_heightConfirmedUnusual) {
      return 'Please verify height $height cm below';
    }
    return null;
  }

  String? _validateDimWeightError() {
    final String wInput = wController.text.trim();
    if (wInput.isEmpty) {
      return AegisAnamnesisValidationLabels.enterValue;
    }
    final num? weight = num.tryParse(wInput.replaceAll(',', '.'));
    if (weight == null || weight < 20 || weight > 500) {
      return 'Please enter a valid weight (20-500 kg)';
    }
    if (((weight >= 20 && weight < 30) || (weight > 250 && weight <= 500)) &&
        !_weightConfirmedUnusual) {
      return 'Please verify weight $weight kg below';
    }
    return null;
  }

  String? _validateDimWeightChangeAmountError(num? currentWeight) {
    if (_weightChangeStatus != 'Gained' && _weightChangeStatus != 'Lost') {
      return null;
    }
    final amtStr = _weightChangeAmountController.text.trim();
    if (amtStr.isEmpty) {
      return AegisAnamnesisValidationLabels.enterValue;
    }
    final amt = num.tryParse(amtStr.replaceAll(',', '.'));
    if (amt == null || amt <= 0) {
      return 'Please enter a positive number of kilograms for your weight change';
    }
    if (_weightChangeStatus == 'Lost' &&
        currentWeight != null &&
        amt >= currentWeight) {
      return 'Weight loss ($amt kg) cannot exceed or equal your current weight ($currentWeight kg)';
    }
    return null;
  }

  void _handleDimensionsNext() {
    final vault = context.read<VaultService>();
    FocusScope.of(context).unfocus();

    final String? hErr = _validateDimHeightError();
    if (hErr != null) {
      _triggerStage2InlineError(
        targetKey: _dimHeightKey,
        applyError: () => _dimHeightError = hErr,
      );
      return;
    }

    final String? wErr = _validateDimWeightError();
    if (wErr != null) {
      _triggerStage2InlineError(
        targetKey: _dimWeightKey,
        applyError: () => _dimWeightError = wErr,
      );
      return;
    }

    final num height = num.parse(hController.text.trim().replaceAll(',', '.'));
    final num weight = num.parse(wController.text.trim().replaceAll(',', '.'));

    if (_weightChangeStatus == null) {
      _triggerStage2InlineError(
        targetKey: _dimWeightChangeStatusKey,
        applyError: () => _dimWeightChangeStatusError =
            AegisAnamnesisValidationLabels.selectOption,
      );
      return;
    }

    if (_weightChangeStatus == 'Gained' || _weightChangeStatus == 'Lost') {
      final String? amtErr = _validateDimWeightChangeAmountError(weight);
      if (amtErr != null) {
        _triggerStage2InlineError(
          targetKey: _dimWeightChangeAmountKey,
          applyError: () => _dimWeightChangeAmountError = amtErr,
        );
        return;
      }
      if (_weightChangeIntentional == null) {
        _triggerStage2InlineError(
          targetKey: _dimWeightChangeIntentionalKey,
          applyError: () => _dimWeightChangeIntentionalError =
              AegisAnamnesisValidationLabels.selectOption,
        );
        return;
      }
    }

    setState(_clearStage2InlineErrors);
    _clearError();

    vault.saveAnamnesis('height', height.toString());
    vault.saveAnamnesis('weight', weight.toString());
    if (_heightConfirmedUnusual) {
      vault.saveAnamnesis('height_confirmed_unusual', true);
    } else {
      vault.removeAnamnesisKeys(['height_confirmed_unusual']);
    }
    if (_weightConfirmedUnusual) {
      vault.saveAnamnesis('weight_confirmed_unusual', true);
    } else {
      vault.removeAnamnesisKeys(['weight_confirmed_unusual']);
    }

    if (_weightChangeStatus != null) {
      vault.saveAnamnesis('weight_change_status', _weightChangeStatus);
      if (_weightChangeStatus == 'Gained' || _weightChangeStatus == 'Lost') {
        final amt = num.parse(
          _weightChangeAmountController.text.replaceAll(',', '.').trim(),
        );
        vault.saveAnamnesis('weight_change_amount', amt);
        vault.saveAnamnesis(
          'weight_change_intentional',
          _weightChangeIntentional,
        );
      } else {
        vault.removeAnamnesisKeys([
          'weight_change_amount',
          'weight_change_intentional',
        ]);
      }
    }

    _nextPage();
  }

  Widget _stepDimensions() {
    final vault = context.read<VaultService>();

    final isUnusualHeight = () {
      final h = num.tryParse(hController.text.replaceAll(',', '.').trim());
      return h != null && ((h >= 50 && h < 100) || (h > 220 && h <= 260));
    }();

    final isUnusualWeight = () {
      final w = num.tryParse(wController.text.replaceAll(',', '.').trim());
      return w != null && ((w >= 20 && w < 30) || (w > 250 && w <= 500));
    }();

    final bool showWeightChangeSubpanel =
        _weightChangeStatus == 'Gained' || _weightChangeStatus == 'Lost';

    return AnamnesisObsidianStepContainer(
      title: 'Your Dimensions',
      subtitle:
          '«Your height and weight are needed to calculate metabolic load.»',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('dimensions_next_button'),
        label: 'NEXT',
        onPressed: _handleDimensionsNext,
      ),
      children: [
        AnamnesisSectionCard(
          key: _dimHeightKey,
          hasError: _dimHeightError != null,
          errorText: _dimHeightError,
          errorBadgeKey: const Key('dim_height_error_badge'),
          flashOnError: true,
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              AnamnesisObsidianInputWell(
                key: const Key('dim_height_input'),
                controller: hController,
                caption: 'HEIGHT (CM)',
                hintText: 'Height (cm)',
                keyboardType:
                    const TextInputType.numberWithOptions(decimal: true),
                hasError: _dimHeightError != null,
                flashOnError: true,
                onChanged: (_) {
                  setState(() {
                    _heightConfirmedUnusual = false;
                    if (_dimHeightError != null) {
                      _dimHeightError = _validateDimHeightError();
                    }
                  });
                },
              ),
              if (isUnusualHeight && !_heightConfirmedUnusual) ...[
                const SizedBox(height: 14),
                _buildObsidianUnusualWarningCard(
                  message:
                      'You entered height: ${hController.text.trim()} cm. Please verify this is accurate.',
                  buttonLabel: 'Confirm height',
                  onConfirm: () {
                    setState(() {
                      _heightConfirmedUnusual = true;
                      if (_dimHeightError != null) {
                        _dimHeightError = _validateDimHeightError();
                      }
                    });
                  },
                ),
              ],
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _dimWeightKey,
          hasError: _dimWeightError != null,
          errorText: _dimWeightError,
          errorBadgeKey: const Key('dim_weight_error_badge'),
          flashOnError: true,
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              AnamnesisObsidianInputWell(
                key: const Key('dim_weight_input'),
                controller: wController,
                caption: 'WEIGHT (KG)',
                hintText: 'Weight (kg)',
                keyboardType:
                    const TextInputType.numberWithOptions(decimal: true),
                hasError: _dimWeightError != null,
                flashOnError: true,
                onChanged: (_) {
                  setState(() {
                    _weightConfirmedUnusual = false;
                    if (_dimWeightError != null) {
                      _dimWeightError = _validateDimWeightError();
                    }
                  });
                },
              ),
              if (isUnusualWeight && !_weightConfirmedUnusual) ...[
                const SizedBox(height: 14),
                _buildObsidianUnusualWarningCard(
                  message:
                      'You entered weight: ${wController.text.trim()} kg. Please verify this is accurate.',
                  buttonLabel: 'Confirm weight',
                  onConfirm: () {
                    setState(() {
                      _weightConfirmedUnusual = true;
                      if (_dimWeightError != null) {
                        _dimWeightError = _validateDimWeightError();
                      }
                    });
                  },
                ),
              ],
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _dimWeightChangeStatusKey,
          title: 'Has your weight changed over the past 3–6 months?',
          hasError: _dimWeightChangeStatusError != null,
          errorText: _dimWeightChangeStatusError,
          errorBadgeKey: const Key('dim_weight_change_status_error_badge'),
          flashOnError: true,
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              AnamnesisObsidianOptionCard(
                label: 'Weight stayed roughly the same',
                isSelected: _weightChangeStatus == 'Stable',
                onTap: () {
                  setState(() {
                    _weightChangeStatus = 'Stable';
                    _dimWeightChangeStatusError = null;
                    _weightChangeAmountController.clear();
                    _weightChangeIntentional = null;
                    _dimWeightChangeAmountError = null;
                    _dimWeightChangeIntentionalError = null;
                  });
                  vault.removeAnamnesisKeys([
                    'weight_change_amount',
                    'weight_change_intentional',
                  ]);
                },
              ),
              const SizedBox(height: 10),
              AnamnesisObsidianOptionCard(
                label: 'Gained weight',
                isSelected: _weightChangeStatus == 'Gained',
                onTap: () => setState(() {
                  _weightChangeStatus = 'Gained';
                  _dimWeightChangeStatusError = null;
                }),
              ),
              const SizedBox(height: 10),
              AnamnesisObsidianOptionCard(
                label: 'Lost weight',
                isSelected: _weightChangeStatus == 'Lost',
                onTap: () => setState(() {
                  _weightChangeStatus = 'Lost';
                  _dimWeightChangeStatusError = null;
                }),
              ),
              const SizedBox(height: 10),
              AnamnesisObsidianOptionCard(
                label: "Not sure / don't track",
                isSelected: _weightChangeStatus == 'Unknown',
                onTap: () {
                  setState(() {
                    _weightChangeStatus = 'Unknown';
                    _dimWeightChangeStatusError = null;
                    _weightChangeAmountController.clear();
                    _weightChangeIntentional = null;
                    _dimWeightChangeAmountError = null;
                    _dimWeightChangeIntentionalError = null;
                  });
                  vault.removeAnamnesisKeys([
                    'weight_change_amount',
                    'weight_change_intentional',
                  ]);
                },
              ),
              if (showWeightChangeSubpanel)
                AnamnesisArgonSubpanel(
                  headerTag: 'PARAMETERS // WEIGHT DYNAMICS',
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      AnamnesisInlineValidationBox(
                        key: _dimWeightChangeAmountKey,
                        hasError: _dimWeightChangeAmountError != null,
                        errorText: _dimWeightChangeAmountError,
                        errorBadgeKey:
                            const Key('dim_weight_change_amount_error_badge'),
                        flashOnError: true,
                        child: AnamnesisObsidianInputWell(
                          key: const Key('dim_weight_change_amount_input'),
                          controller: _weightChangeAmountController,
                          caption: 'CHANGE AMOUNT (KG)',
                          hintText: 'By how many kilograms? (e.g., 5)',
                          keyboardType: const TextInputType.numberWithOptions(
                            decimal: true,
                          ),
                          hasError: _dimWeightChangeAmountError != null,
                          flashOnError: true,
                          onChanged: (_) {
                            if (_dimWeightChangeAmountError != null) {
                              final w = num.tryParse(
                                wController.text.trim().replaceAll(',', '.'),
                              );
                              setState(() {
                                _dimWeightChangeAmountError =
                                    _validateDimWeightChangeAmountError(w);
                              });
                            }
                          },
                        ),
                      ),
                      const SizedBox(height: 14),
                      AnamnesisInlineValidationBox(
                        key: _dimWeightChangeIntentionalKey,
                        title: 'Was this change intentional?',
                        hasError: _dimWeightChangeIntentionalError != null,
                        errorText: _dimWeightChangeIntentionalError,
                        errorBadgeKey: const Key(
                          'dim_weight_change_intentional_error_badge',
                        ),
                        flashOnError: true,
                        child: Wrap(
                          spacing: 8,
                          runSpacing: 8,
                          children: ['Yes', 'No', 'Not sure'].map((opt) {
                            return AnamnesisObsidianChip(
                              label: opt,
                              isSelected: _weightChangeIntentional == opt,
                              onTap: () => setState(() {
                                _weightChangeIntentional = opt;
                                _dimWeightChangeIntentionalError = null;
                              }),
                            );
                          }).toList(),
                        ),
                      ),
                    ],
                  ),
                ),
            ],
          ),
        ),
      ],
    );
  }

  void _handleNicotineNext() {
    final vault = context.read<VaultService>();

    if (_nicotineProducts.isEmpty) {
      _triggerStage2InlineError(
        targetKey: _nicProductsKey,
        applyError: () =>
            _nicProductsError = AegisAnamnesisValidationLabels.selectOption,
      );
      return;
    }

    for (final prod in _nicotineProducts) {
      if (_nicotineProductTenure[prod] == null) {
        final key = _nicTenureKeys.putIfAbsent(prod, () => GlobalKey());
        _triggerStage2InlineError(
          targetKey: key,
          applyError: () {
            _nicTenureErrorProd = prod;
            _nicTenureError = 'Select duration for «$prod»';
          },
        );
        return;
      }
    }

    final List<String> allowedFreqOptions = _nicotineStatus == 'Regular'
        ? _regularNicotineFreqOptions
        : _occasionalNicotineFreqOptions;
    if ((_nicotineStatus == 'Occasional' || _nicotineStatus == 'Regular') &&
        (_nicotineCurrentFrequency == null ||
            !allowedFreqOptions.contains(_nicotineCurrentFrequency))) {
      _triggerStage2InlineError(
        targetKey: _nicFreqKey,
        applyError: () =>
            _nicFreqError = AegisAnamnesisValidationLabels.selectOption,
      );
      return;
    }

    final bool isCigarettesDailyQtyRequired =
        _nicotineProducts.contains('Conventional cigarettes') &&
            _nicotineStatus == 'Regular' &&
            (_nicotineCurrentFrequency == '4–6 days a week' ||
                _nicotineCurrentFrequency == 'Daily');
    final String? cigQty =
        _nicotineQuantities['cigarettes_per_day']?.toString().trim();
    if (isCigarettesDailyQtyRequired && (cigQty == null || cigQty.isEmpty)) {
      _triggerStage2InlineError(
        targetKey: _nicCigarettesPerDayKey,
        applyError: () =>
            _nicCigarettesPerDayError = AegisAnamnesisValidationLabels.enterValue,
      );
      return;
    }

    if (_nicotineStatus == 'Former' && _nicotineQuitWhen == null) {
      _triggerStage2InlineError(
        targetKey: _nicQuitKey,
        applyError: () =>
            _nicQuitError = AegisAnamnesisValidationLabels.selectOption,
      );
      return;
    }

    setState(_clearStage2InlineErrors);
    _clearError();

    final String statusToSave = _nicotineStatus == 'Former'
        ? 'Quit'
        : (_nicotineStatus == 'Occasional' ? 'Occasional' : 'Regular');
    vault.saveAnamnesis('nicotine_status', statusToSave);
    vault.saveAnamnesis('nicotine_products', _nicotineProducts.toList());
    vault.saveAnamnesis(
      'nicotine_product_tenure',
      Map<String, dynamic>.from(_nicotineProductTenure),
    );
    if (_nicotineProductTenure.isNotEmpty) {
      vault.saveAnamnesis(
        'nicotine_years',
        _nicotineProductTenure.values.first,
      );
    }

    if (statusToSave == 'Quit') {
      _nicotineCurrentFrequency = null;
      _nicotineQuantities.clear();
      vault.removeAnamnesisKeys([
        'nicotine_current_frequency',
        'nicotine_quantities',
        'nicotine_freq',
      ]);
      if (_nicotineQuitWhen != null) {
        vault.saveAnamnesis('nicotine_quit_when', _nicotineQuitWhen);
      }
    } else {
      _nicotineQuitWhen = null;
      vault.removeAnamnesisKeys(['nicotine_quit_when']);
      if (!_nicotineProducts.contains('Conventional cigarettes') ||
          _nicotineStatus == 'Occasional') {
        _nicotineQuantities.remove('cigarettes_per_day');
      }
      if (!_nicotineProducts.contains('Heated tobacco (IQOS, etc.)')) {
        _nicotineQuantities.remove('sticks_per_day');
      }
      if (!_nicotineProducts.contains('E-cigarettes / vape')) {
        _nicotineQuantities.remove('vape_nicotine_type');
      }
      if (_nicotineCurrentFrequency != null) {
        vault.saveAnamnesis(
          'nicotine_current_frequency',
          _nicotineCurrentFrequency,
        );
        vault.saveAnamnesis('nicotine_freq', _nicotineCurrentFrequency);
      }
      if (_nicotineQuantities.isNotEmpty) {
        vault.saveAnamnesis(
          'nicotine_quantities',
          Map<String, dynamic>.from(_nicotineQuantities),
        );
      } else {
        vault.removeAnamnesisKeys(['nicotine_quantities']);
      }
    }

    _nextPage();
  }

  Widget _stepNicotine() {
    final vault = context.read<VaultService>();

    const productOptions = [
      'Conventional cigarettes',
      'E-cigarettes / vape',
      'Heated tobacco (IQOS, etc.)',
      'Waterpipe / hookah',
      'Other inhaled nicotine products',
    ];

    const tenureOptions = [
      'Less than 1 year',
      '1–3 years',
      '3–5 years',
      '5–10 years',
      'More than 10 years',
    ];

    final List<String> freqOptions = _nicotineStatus == 'Regular'
        ? _regularNicotineFreqOptions
        : _occasionalNicotineFreqOptions;

    const quitOptions = [
      'Less than 1 month ago',
      '1–6 months ago',
      '6–12 months ago',
      '1–5 years ago',
      'More than 5 years ago',
    ];

    final bool showCigarettesPerDay =
        _nicotineStatus == 'Regular' &&
            _nicotineProducts.contains('Conventional cigarettes');
    final bool isCigarettesDailyQtyRequired = showCigarettesPerDay;
    final bool hasIntakeQuantities =
        (_nicotineStatus == 'Occasional' || _nicotineStatus == 'Regular') &&
            (showCigarettesPerDay ||
                _nicotineProducts.contains('Heated tobacco (IQOS, etc.)') ||
                _nicotineProducts.contains('E-cigarettes / vape'));

    return AnamnesisObsidianStepContainer(
      title: 'Nicotine',
      subtitle: '«Nicotine interaction directly affects blood viscosity.»',
      bottomBar: _nicotineSubStep == 0
          ? null
          : AnamnesisObsidianActionButton(
              buttonKey: const Key('nicotine_next_button'),
              label: 'NEXT',
              onPressed: _handleNicotineNext,
            ),
      children: _nicotineSubStep == 0
          ? [
              AnamnesisSectionCard(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    AnamnesisObsidianOptionCard(
                      label: 'Never used',
                      leadingIcon: Icons.smoke_free_rounded,
                      isSelected: _nicotineStatus == 'Never',
                      onTap: () {
                        setState(() {
                          _nicotineStatus = 'Never';
                          _nicotineProducts.clear();
                          _nicotineProductTenure.clear();
                          _nicotineCurrentFrequency = null;
                          _nicotineQuantities.clear();
                          _nicotineQuitWhen = null;
                          _clearStage2InlineErrors();
                        });
                        vault.saveAnamnesis('nicotine_status', 'Non-user');
                        vault.removeAnamnesisKeys([
                          'nicotine_products',
                          'nicotine_product_tenure',
                          'nicotine_current_frequency',
                          'nicotine_quantities',
                          'nicotine_quit_when',
                          'nicotine_years',
                          'nicotine_freq',
                        ]);
                        _nextPage();
                      },
                    ),
                    const SizedBox(height: 10),
                    AnamnesisObsidianOptionCard(
                      label: 'Occasionally',
                      leadingIcon: Icons.timelapse_rounded,
                      isSelected: _nicotineStatus == 'Occasional',
                      onTap: () {
                        _clearError();
                        bool clearedIncompatibleFreq = false;
                        final bool hadCigarettesQty =
                            _nicotineQuantities.containsKey('cigarettes_per_day');
                        setState(() {
                          _nicotineStatus = 'Occasional';
                          _nicotineQuitWhen = null;
                          if (_nicotineCurrentFrequency != null &&
                              !_occasionalNicotineFreqOptions
                                  .contains(_nicotineCurrentFrequency)) {
                            _nicotineCurrentFrequency = null;
                            clearedIncompatibleFreq = true;
                          }
                          _nicotineQuantities.remove('cigarettes_per_day');
                          _nicotineSubStep = 1;
                          _clearStage2InlineErrors();
                        });
                        if (clearedIncompatibleFreq) {
                          vault.removeAnamnesisKeys([
                            'nicotine_current_frequency',
                            'nicotine_freq',
                          ]);
                        }
                        if (hadCigarettesQty ||
                            vault.getSystemContext('global')['nicotine_quantities']
                                is Map) {
                          if (_nicotineQuantities.isEmpty) {
                            vault.removeAnamnesisKeys(['nicotine_quantities']);
                          } else {
                            vault.saveAnamnesis(
                              'nicotine_quantities',
                              Map<String, dynamic>.from(_nicotineQuantities),
                            );
                          }
                        }
                      },
                    ),
                    const SizedBox(height: 10),
                    AnamnesisObsidianOptionCard(
                      label: 'Regularly',
                      leadingIcon: Icons.smoking_rooms_rounded,
                      isSelected: _nicotineStatus == 'Regular',
                      onTap: () {
                        _clearError();
                        bool clearedIncompatibleFreq = false;
                        setState(() {
                          _nicotineStatus = 'Regular';
                          _nicotineQuitWhen = null;
                          if (_nicotineCurrentFrequency != null &&
                              !_regularNicotineFreqOptions
                                  .contains(_nicotineCurrentFrequency)) {
                            _nicotineCurrentFrequency = null;
                            clearedIncompatibleFreq = true;
                          }
                          _nicotineSubStep = 1;
                          _clearStage2InlineErrors();
                        });
                        if (clearedIncompatibleFreq) {
                          vault.removeAnamnesisKeys([
                            'nicotine_current_frequency',
                            'nicotine_freq',
                          ]);
                        }
                      },
                    ),
                    const SizedBox(height: 10),
                    AnamnesisObsidianOptionCard(
                      label: 'Former smoker / user',
                      leadingIcon: Icons.history_rounded,
                      isSelected: _nicotineStatus == 'Former',
                      onTap: () {
                        _clearError();
                        setState(() {
                          _nicotineStatus = 'Former';
                          _nicotineCurrentFrequency = null;
                          _nicotineQuantities.clear();
                          _nicotineSubStep = 1;
                          _clearStage2InlineErrors();
                        });
                      },
                    ),
                    const SizedBox(height: 10),
                    AnamnesisObsidianOptionCard(
                      label: 'Prefer not to answer',
                      leadingIcon: Icons.visibility_off_outlined,
                      isSelected: _nicotineStatus == 'Prefer not to say',
                      onTap: () {
                        setState(() {
                          _nicotineStatus = 'Prefer not to say';
                          _nicotineProducts.clear();
                          _nicotineProductTenure.clear();
                          _nicotineCurrentFrequency = null;
                          _nicotineQuantities.clear();
                          _nicotineQuitWhen = null;
                          _clearStage2InlineErrors();
                        });
                        vault.saveAnamnesis(
                          'nicotine_status',
                          'Prefer not to say',
                        );
                        vault.removeAnamnesisKeys([
                          'nicotine_products',
                          'nicotine_product_tenure',
                          'nicotine_current_frequency',
                          'nicotine_quantities',
                          'nicotine_quit_when',
                          'nicotine_years',
                          'nicotine_freq',
                        ]);
                        _nextPage();
                      },
                    ),
                  ],
                ),
              ),
            ]
          : [
              AnamnesisSectionCard(
                key: _nicProductsKey,
                title: 'Select products:',
                hasError: _nicProductsError != null,
                errorText: _nicProductsError,
                errorBadgeKey: const Key('nic_products_error_badge'),
                flashOnError: true,
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    for (int i = 0; i < productOptions.length; i++) ...[
                      if (i > 0) const SizedBox(height: 10),
                      AnamnesisObsidianOptionCard(
                        label: productOptions[i],
                        isSelected:
                            _nicotineProducts.contains(productOptions[i]),
                        onTap: () {
                          final prod = productOptions[i];
                          final isSel = _nicotineProducts.contains(prod);
                          setState(() {
                            _nicProductsError = null;
                            if (isSel) {
                              _nicotineProducts.remove(prod);
                              _nicotineProductTenure.remove(prod);
                              if (_nicTenureErrorProd == prod) {
                                _nicTenureErrorProd = null;
                                _nicTenureError = null;
                              }
                              if (prod == 'Conventional cigarettes') {
                                _nicotineQuantities.remove('cigarettes_per_day');
                                _nicCigarettesPerDayError = null;
                              } else if (prod == 'Heated tobacco (IQOS, etc.)') {
                                _nicotineQuantities.remove('sticks_per_day');
                              } else if (prod == 'E-cigarettes / vape') {
                                _nicotineQuantities
                                    .remove('vape_nicotine_type');
                              }
                            } else {
                              _nicotineProducts.add(prod);
                            }
                          });
                        },
                      ),
                    ],
                    if (_nicotineProducts.isNotEmpty)
                      AnamnesisArgonSubpanel(
                        headerTag: 'PARAMETERS // PRODUCT TENURE',
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.stretch,
                          children: [
                            const Text(
                              'Duration of use for selected products:',
                              style: TextStyle(
                                color: AegisAnamnesisTokens.textPrimary,
                                fontSize: 13.5,
                                fontWeight: FontWeight.w600,
                              ),
                            ),
                            const SizedBox(height: 12),
                            for (final prod in _nicotineProducts) ...[
                              AnamnesisInlineValidationBox(
                                key: _nicTenureKeys.putIfAbsent(
                                  prod,
                                  () => GlobalKey(),
                                ),
                                title: '• $prod:',
                                hasError: _nicTenureErrorProd == prod &&
                                    _nicTenureError != null,
                                errorText: _nicTenureErrorProd == prod
                                    ? _nicTenureError
                                    : null,
                                flashOnError: true,
                                child: Wrap(
                                  spacing: 8,
                                  runSpacing: 8,
                                  children: tenureOptions.map((t) {
                                    return AnamnesisObsidianChip(
                                      label: t,
                                      isSelected:
                                          _nicotineProductTenure[prod] == t,
                                      onTap: () => setState(() {
                                        _nicotineProductTenure[prod] = t;
                                        if (_nicTenureErrorProd == prod) {
                                          _nicTenureErrorProd = null;
                                          _nicTenureError = null;
                                        }
                                      }),
                                    );
                                  }).toList(),
                                ),
                              ),
                              const SizedBox(height: 12),
                            ],
                          ],
                        ),
                      ),
                  ],
                ),
              ),
              if (_nicotineStatus == 'Occasional' ||
                  _nicotineStatus == 'Regular') ...[
                const SizedBox(height: 16),
                AnamnesisSectionCard(
                  key: _nicFreqKey,
                  title: 'Frequency of use:',
                  hasError: _nicFreqError != null,
                  errorText: _nicFreqError,
                  errorBadgeKey: const Key('nic_freq_error_badge'),
                  flashOnError: true,
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      for (int i = 0; i < freqOptions.length; i++) ...[
                        if (i > 0) const SizedBox(height: 10),
                        AnamnesisObsidianOptionCard(
                          label: freqOptions[i],
                          isSelected:
                              _nicotineCurrentFrequency == freqOptions[i],
                          onTap: () => setState(() {
                            _nicotineCurrentFrequency = freqOptions[i];
                            _nicFreqError = null;
                          }),
                        ),
                      ],
                      if (hasIntakeQuantities)
                        AnamnesisArgonSubpanel(
                          headerTag: isCigarettesDailyQtyRequired
                              ? 'PARAMETERS // INTAKE QUANTITIES'
                              : 'PARAMETERS // INTAKE QUANTITIES (OPTIONAL)',
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.stretch,
                            children: [
                              if (showCigarettesPerDay) ...[
                                AnamnesisInlineValidationBox(
                                  key: _nicCigarettesPerDayKey,
                                  title: 'Cigarettes per day:',
                                  titleColor: AegisAnamnesisTokens.textSecondary,
                                  hasError: _nicCigarettesPerDayError != null,
                                  errorText: _nicCigarettesPerDayError,
                                  errorBadgeKey: const Key(
                                    'nic_cigarettes_per_day_error_badge',
                                  ),
                                  child: Wrap(
                                    spacing: 8,
                                    runSpacing: 8,
                                    children: ['1–5', '6–10', '11–20', '20+']
                                        .map((q) {
                                      final isSel =
                                          _nicotineQuantities[
                                                  'cigarettes_per_day'] ==
                                              q;
                                      return AnamnesisObsidianChip(
                                        label: q,
                                        isSelected: isSel,
                                        onTap: () => setState(() {
                                          if (isSel) {
                                            _nicotineQuantities
                                                .remove('cigarettes_per_day');
                                          } else {
                                            _nicotineQuantities[
                                                'cigarettes_per_day'] = q;
                                            _nicCigarettesPerDayError = null;
                                          }
                                        }),
                                      );
                                    }).toList(),
                                  ),
                                ),
                              ],
                              if (_nicotineProducts.contains(
                                  'Heated tobacco (IQOS, etc.)')) ...[
                                if (showCigarettesPerDay)
                                  const SizedBox(height: 14),
                                const Text(
                                  'Heated tobacco sticks per day:',
                                  style: TextStyle(
                                    color: AegisAnamnesisTokens.textSecondary,
                                    fontSize: 13,
                                    fontWeight: FontWeight.w600,
                                  ),
                                ),
                                const SizedBox(height: 8),
                                Wrap(
                                  spacing: 8,
                                  runSpacing: 8,
                                  children: ['1–5', '6–10', '11–20', '20+']
                                      .map((q) {
                                    final isSel =
                                        _nicotineQuantities['sticks_per_day'] ==
                                            q;
                                    return AnamnesisObsidianChip(
                                      label: q,
                                      isSelected: isSel,
                                      onTap: () => setState(() {
                                        if (isSel) {
                                          _nicotineQuantities
                                              .remove('sticks_per_day');
                                        } else {
                                          _nicotineQuantities[
                                              'sticks_per_day'] = q;
                                        }
                                      }),
                                    );
                                  }).toList(),
                                ),
                              ],
                              if (_nicotineProducts
                                  .contains('E-cigarettes / vape')) ...[
                                if (showCigarettesPerDay ||
                                    _nicotineProducts.contains(
                                        'Heated tobacco (IQOS, etc.)'))
                                  const SizedBox(height: 14),
                                const Text(
                                  'Vape nicotine type:',
                                  style: TextStyle(
                                    color: AegisAnamnesisTokens.textSecondary,
                                    fontSize: 13,
                                    fontWeight: FontWeight.w600,
                                  ),
                                ),
                                const SizedBox(height: 8),
                                Wrap(
                                  spacing: 8,
                                  runSpacing: 8,
                                  children: [
                                    'Salt nicotine',
                                    'Freebase nicotine',
                                    'Nicotine-free',
                                    'Not sure',
                                  ].map((q) {
                                    final isSel =
                                        _nicotineQuantities['vape_nicotine_type'] ==
                                            q;
                                    return AnamnesisObsidianChip(
                                      label: q,
                                      isSelected: isSel,
                                      onTap: () => setState(() {
                                        if (isSel) {
                                          _nicotineQuantities
                                              .remove('vape_nicotine_type');
                                        } else {
                                          _nicotineQuantities[
                                              'vape_nicotine_type'] = q;
                                        }
                                      }),
                                    );
                                  }).toList(),
                                ),
                              ],
                            ],
                          ),
                        ),
                    ],
                  ),
                ),
              ],
              if (_nicotineStatus == 'Former') ...[
                const SizedBox(height: 16),
                AnamnesisSectionCard(
                  key: _nicQuitKey,
                  title: 'When did you quit?',
                  hasError: _nicQuitError != null,
                  errorText: _nicQuitError,
                  errorBadgeKey: const Key('nic_quit_error_badge'),
                  flashOnError: true,
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      for (int i = 0; i < quitOptions.length; i++) ...[
                        if (i > 0) const SizedBox(height: 10),
                        AnamnesisObsidianOptionCard(
                          label: quitOptions[i],
                          isSelected: _nicotineQuitWhen == quitOptions[i],
                          onTap: () => setState(() {
                            _nicotineQuitWhen = quitOptions[i];
                            _nicQuitError = null;
                          }),
                        ),
                      ],
                    ],
                  ),
                ),
              ],
            ],
    );
  }

  static const List<String> _alcoholTypesOrder = [
    'Beer',
    'Wine',
    'Sparkling wine / Champagne',
    'Cocktails / Cider',
    'Alcoholic energy drinks',
    'Strong spirits (40%+)',
    'Spirits (<40%)',
    'Other',
  ];

  void _handleAlcoholNext() {
    final vault = context.read<VaultService>();
    FocusScope.of(context).unfocus();

    if (_alcoholTypes.isEmpty) {
      _triggerStage2InlineError(
        targetKey: _alcTypesKey,
        applyError: () =>
            _alcTypesError = AegisAnamnesisValidationLabels.selectOption,
      );
      return;
    }

    final orderedTypes =
        _alcoholTypesOrder.where((t) => _alcoholTypes.contains(t)).toList();
    final missingVolumeTypes = orderedTypes
        .where((t) => (_alcoholVolumes[t] ?? '').trim().isEmpty)
        .toList();
    if (missingVolumeTypes.isNotEmpty) {
      final firstMissing = missingVolumeTypes.first;
      final key = _alcVolumeKeys.putIfAbsent(firstMissing, () => GlobalKey());
      final drinkLabel = missingVolumeTypes.length == 1
          ? '«$firstMissing»'
          : missingVolumeTypes.map((t) => '«$t»').join(', ');
      _triggerStage2InlineError(
        targetKey: key,
        applyError: () {
          _alcVolumeErrorType = firstMissing;
          _alcVolumeError = 'Select average serving volume for $drinkLabel';
        },
      );
      return;
    }

    setState(_clearStage2InlineErrors);
    _clearError();
    _alcoholVolumes.removeWhere((k, _) => !_alcoholTypes.contains(k));
    final activeVolumes = <String, dynamic>{
      for (final t in orderedTypes) t: _alcoholVolumes[t]!,
    };

    vault.saveAnamnesis('alcohol_status', _alcoholStatus ?? 'Rarely');
    vault.saveAnamnesis('alcohol_types', orderedTypes);
    vault.saveAnamnesis('alcohol_volumes', activeVolumes);
    vault.saveAnamnesis('alcohol_type', orderedTypes.first);

    final comment = _alcoholCommentController.text.trim();
    if (comment.isNotEmpty) {
      vault.saveAnamnesis('alcohol_comment', comment, userText: comment);
      vault.saveAnamnesis('user_text_alcohol', comment);
    } else {
      vault.removeAnamnesisKeys([
        'alcohol_comment',
        'user_text_alcohol',
        'text_alcohol',
      ]);
    }

    _nextPage();
  }

  Widget _stepAlcohol() {
    final vault = context.read<VaultService>();

    final volumePresets = {
      'Beer': ['0.33 L', '0.5 L', '1 L', '1.5 L+'],
      'Wine': ['150 ml (glass)', '300 ml', '750 ml (bottle)'],
      'Sparkling wine / Champagne': [
        '150 ml (glass)',
        '300 ml',
        '750 ml (bottle)',
      ],
      'Cocktails / Cider': ['200 ml', '400 ml', '600 ml+'],
      'Alcoholic energy drinks': ['250 ml', '500 ml', '1 L+'],
      'Strong spirits (40%+)': ['50 ml (shot)', '100 ml', '200 ml', '500 ml+'],
      'Spirits (<40%)': ['50 ml (shot)', '100 ml', '200 ml', '500 ml+'],
      'Other': ['100 ml', '250 ml', '500 ml+'],
    };

    return AnamnesisObsidianStepContainer(
      title: 'Alcohol',
      subtitle:
          '«Frequency helps distinguish temporary noise from systemic issues.»',
      bottomBar: _alcoholSubStep == 0
          ? null
          : AnamnesisObsidianActionButton(
              buttonKey: const Key('alcohol_next_button'),
              label: 'NEXT',
              onPressed: _handleAlcoholNext,
            ),
      children: _alcoholSubStep == 0
          ? [
              AnamnesisSectionCard(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    AnamnesisObsidianOptionCard(
                      label: 'Non-drinker (I do not drink alcohol)',
                      leadingIcon: Icons.no_drinks_rounded,
                      isSelected: _alcoholStatus == 'Non-drinker',
                      onTap: () {
                        setState(() {
                          _alcoholStatus = 'Non-drinker';
                          _alcoholTypes.clear();
                          _alcoholVolumes.clear();
                          _alcoholCommentController.clear();
                          _clearStage2InlineErrors();
                        });
                        vault.saveAnamnesis('alcohol_status', 'Non-drinker');
                        vault.removeAnamnesisKeys([
                          'alcohol_types',
                          'alcohol_volumes',
                          'alcohol_comment',
                          'alcohol_type',
                          'user_text_alcohol',
                        ]);
                        _nextPage();
                      },
                    ),
                    const SizedBox(height: 10),
                    AnamnesisObsidianOptionCard(
                      label: 'Less than once a month',
                      leadingIcon: Icons.local_bar_outlined,
                      isSelected: _alcoholStatus == 'Rarely',
                      onTap: () {
                        _clearError();
                        setState(() {
                          _alcoholStatus = 'Rarely';
                          _alcoholSubStep = 1;
                          _clearStage2InlineErrors();
                        });
                      },
                    ),
                    const SizedBox(height: 10),
                    AnamnesisObsidianOptionCard(
                      label: '1–3 times a month',
                      leadingIcon: Icons.local_bar_outlined,
                      isSelected: _alcoholStatus == '1-3/month',
                      onTap: () {
                        _clearError();
                        setState(() {
                          _alcoholStatus = '1-3/month';
                          _alcoholSubStep = 1;
                          _clearStage2InlineErrors();
                        });
                      },
                    ),
                    const SizedBox(height: 10),
                    AnamnesisObsidianOptionCard(
                      label: '1–2 times a week',
                      leadingIcon: Icons.local_bar_rounded,
                      isSelected: _alcoholStatus == '1-2/week',
                      onTap: () {
                        _clearError();
                        setState(() {
                          _alcoholStatus = '1-2/week';
                          _alcoholSubStep = 1;
                          _clearStage2InlineErrors();
                        });
                      },
                    ),
                    const SizedBox(height: 10),
                    AnamnesisObsidianOptionCard(
                      label: '3 or more times a week',
                      leadingIcon: Icons.wine_bar_rounded,
                      isSelected: _alcoholStatus == '>=3/week',
                      onTap: () {
                        _clearError();
                        setState(() {
                          _alcoholStatus = '>=3/week';
                          _alcoholSubStep = 1;
                          _clearStage2InlineErrors();
                        });
                      },
                    ),
                    const SizedBox(height: 10),
                    AnamnesisObsidianOptionCard(
                      label: 'Prefer not to answer',
                      leadingIcon: Icons.visibility_off_outlined,
                      isSelected: _alcoholStatus == 'Prefer not to say',
                      onTap: () {
                        _clearError();
                        setState(() {
                          _alcoholStatus = 'Prefer not to say';
                          _alcoholTypes.clear();
                          _alcoholVolumes.clear();
                          _alcoholCommentController.clear();
                          _clearStage2InlineErrors();
                        });
                        vault.saveAnamnesis(
                          'alcohol_status',
                          'Prefer not to say',
                        );
                        vault.removeAnamnesisKeys([
                          'alcohol_types',
                          'alcohol_volumes',
                          'alcohol_comment',
                          'alcohol_type',
                          'user_text_alcohol',
                          'text_alcohol',
                        ]);
                        _nextPage();
                      },
                    ),
                  ],
                ),
              ),
            ]
          : [
              AnamnesisSectionCard(
                key: _alcTypesKey,
                title: 'What do you usually drink?',
                hasError: _alcTypesError != null,
                errorText: _alcTypesError,
                errorBadgeKey: const Key('alc_types_error_badge'),
                flashOnError: true,
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    for (int i = 0; i < _alcoholTypesOrder.length; i++) ...[
                      if (i > 0) const SizedBox(height: 10),
                      Builder(
                        builder: (context) {
                          final type = _alcoholTypesOrder[i];
                          final isSel = _alcoholTypes.contains(type);
                          return Column(
                            crossAxisAlignment: CrossAxisAlignment.stretch,
                            children: [
                              AnamnesisObsidianOptionCard(
                                label: type,
                                isSelected: isSel,
                                onTap: () {
                                  _clearError();
                                  setState(() {
                                    _alcTypesError = null;
                                    if (isSel) {
                                      _alcoholTypes.remove(type);
                                      _alcoholVolumes.remove(type);
                                      if (_alcVolumeErrorType == type) {
                                        _alcVolumeErrorType = null;
                                        _alcVolumeError = null;
                                      }
                                    } else {
                                      _alcoholTypes.add(type);
                                    }
                                  });
                                },
                              ),
                              if (isSel)
                                AnamnesisArgonSubpanel(
                                  headerTag: 'PARAMETERS // SERVING VOLUME',
                                  child: AnamnesisInlineValidationBox(
                                    key: _alcVolumeKeys.putIfAbsent(
                                      type,
                                      () => GlobalKey(),
                                    ),
                                    hasError: _alcVolumeErrorType == type &&
                                        _alcVolumeError != null,
                                    errorText: _alcVolumeErrorType == type
                                        ? _alcVolumeError
                                        : null,
                                    flashOnError: true,
                                    child: Wrap(
                                      spacing: 8,
                                      runSpacing: 8,
                                      children: (volumePresets[type] ??
                                              ['100 ml', '250 ml', '500 ml'])
                                          .map((vol) {
                                        final isVol =
                                            _alcoholVolumes[type] == vol;
                                        return AnamnesisObsidianChip(
                                          label: vol,
                                          isSelected: isVol,
                                          onTap: () {
                                            _clearError();
                                            setState(() {
                                              if (!isVol) {
                                                _alcoholVolumes[type] = vol;
                                                if (_alcVolumeErrorType ==
                                                    type) {
                                                  _alcVolumeErrorType = null;
                                                  _alcVolumeError = null;
                                                }
                                              } else {
                                                _alcoholVolumes.remove(type);
                                              }
                                            });
                                          },
                                        );
                                      }).toList(),
                                    ),
                                  ),
                                ),
                            ],
                          );
                        },
                      ),
                    ],
                  ],
                ),
              ),
              const SizedBox(height: 16),
              AnamnesisSectionCard(
                child: AnamnesisObsidianInputWell(
                  key: const Key('alc_comment_input'),
                  controller: _alcoholCommentController,
                  caption: 'NOTES OR COMMENTS (OPTIONAL)',
                  hintText: 'Notes or comments (optional)',
                  showClearAction: true,
                  onClear: () => _clearVaultTextKeysIfPresent(vault, [
                    'alcohol_comment',
                    'user_text_alcohol',
                    'text_alcohol',
                  ]),
                ),
              ),
            ],
    );
  }

  static const List<String> _specSubstanceOptions = [
    'Cannabis / Marijuana',
    'Stimulants',
    'Non-prescribed sedatives',
    'Non-prescribed opioids',
    'Other psychoactive substances',
    'Used in the past, not currently',
  ];

  void _handleSpecFactorsNext() {
    final vault = context.read<VaultService>();
    FocusScope.of(context).unfocus();

    final hasSubstanceSelected =
        _substanceTypes.any((s) => _specSubstanceOptions.contains(s));

    if (_substanceTypes.isEmpty) {
      _triggerStage2InlineError(
        targetKey: _specTypesKey,
        applyError: () =>
            _specTypesError = AegisAnamnesisValidationLabels.selectOption,
      );
      return;
    }

    if (hasSubstanceSelected && _substanceLastUse == null) {
      _triggerStage2InlineError(
        targetKey: _specLastUseKey,
        applyError: () =>
            _specLastUseError = AegisAnamnesisValidationLabels.selectOption,
      );
      return;
    }

    setState(_clearStage2InlineErrors);
    _clearError();

    vault.saveAnamnesis('substance_types', _substanceTypes.toList());
    vault.saveAnamnesis('spec_factors', _substanceTypes.join(', '));

    if (hasSubstanceSelected) {
      vault.saveAnamnesis('substance_last_use', _substanceLastUse);
      final note = _substanceNotesController.text.trim();
      if (note.isNotEmpty) {
        vault.saveAnamnesis('substance_notes', note, userText: note);
        vault.saveAnamnesis('user_text_spec_factors', note);
      } else {
        vault.removeAnamnesisKeys([
          'substance_notes',
          'user_text_spec_factors',
          'text_spec_factors',
        ]);
      }
    } else {
      vault.removeAnamnesisKeys([
        'substance_last_use',
        'substance_notes',
        'user_text_spec_factors',
        'text_spec_factors',
      ]);
    }

    _nextPage();
  }

  Widget _stepSpecFactors() {
    final vault = context.read<VaultService>();

    const lastUseOptions = [
      'Less than 7 days ago',
      '7 days to 1 month ago',
      'More than 1 month ago',
      'Prefer not to say',
    ];

    final selectedSubstances = _specSubstanceOptions
        .where((s) => _substanceTypes.contains(s))
        .toList();
    final hasSubstanceSelected = selectedSubstances.isNotEmpty;

    return AnamnesisObsidianStepContainer(
      title: 'Additional Health Factors',
      subtitle:
          '«Certain substances can affect sleep, heart rate, blood pressure, and lab results. You may choose Prefer not to answer.»',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('spec_factors_next_button'),
        label: 'NEXT',
        onPressed: _handleSpecFactorsNext,
      ),
      children: [
        AnamnesisSectionCard(
          key: _specTypesKey,
          title: 'Exposure / substance screening:',
          hasError: _specTypesError != null,
          errorText: _specTypesError,
          errorBadgeKey: const Key('spec_types_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < _specSubstanceOptions.length; i++) ...[
                if (i > 0) const SizedBox(height: 10),
                AnamnesisObsidianOptionCard(
                  label: _specSubstanceOptions[i],
                  isSelected:
                      _substanceTypes.contains(_specSubstanceOptions[i]),
                  onTap: () {
                    final sub = _specSubstanceOptions[i];
                    final isSel = _substanceTypes.contains(sub);
                    setState(() {
                      _specTypesError = null;
                      _substanceTypes.remove('None');
                      _substanceTypes.remove('Prefer not to say');
                      _substanceTypes.remove('Не употребляю');
                      _substanceTypes.remove('Предпочитаю не отвечать');
                      if (isSel) {
                        _substanceTypes.remove(sub);
                        if (!_substanceTypes
                            .any((s) => _specSubstanceOptions.contains(s))) {
                          _specLastUseError = null;
                        }
                      } else {
                        _substanceTypes.add(sub);
                      }
                    });
                  },
                ),
              ],
              if (hasSubstanceSelected) ...[
                AnamnesisArgonSubpanel(
                  headerTag: 'PARAMETERS // LAST EXPOSURE (SHARED)',
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      Text(
                        'Applies to selected (${selectedSubstances.length}): ${selectedSubstances.join(', ')}',
                        key: const Key('spec_shared_factors_summary'),
                        style: const TextStyle(
                          color: AegisAnamnesisTokens.textSecondary,
                          fontSize: 12.5,
                          height: 1.35,
                        ),
                      ),
                      const SizedBox(height: 12),
                      AnamnesisInlineValidationBox(
                        key: _specLastUseKey,
                        title: 'When was the last time?',
                        hasError: _specLastUseError != null,
                        errorText: _specLastUseError,
                        errorBadgeKey: const Key('spec_last_use_error_badge'),
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.stretch,
                          children: [
                            for (int i = 0; i < lastUseOptions.length; i++) ...[
                              if (i > 0) const SizedBox(height: 10),
                              AnamnesisObsidianOptionCard(
                                label: lastUseOptions[i],
                                isSelected:
                                    _substanceLastUse == lastUseOptions[i],
                                compact: true,
                                onTap: () => setState(() {
                                  _substanceLastUse = lastUseOptions[i];
                                  _specLastUseError = null;
                                }),
                              ),
                            ],
                          ],
                        ),
                      ),
                      const SizedBox(height: 14),
                      AnamnesisObsidianInputWell(
                        key: const Key('spec_notes_input'),
                        controller: _substanceNotesController,
                        caption: 'NOTES OR COMMENTS (OPTIONAL)',
                        hintText: 'Notes or comments (optional)',
                        showClearAction: true,
                        onClear: () => _clearVaultTextKeysIfPresent(vault, [
                          'substance_notes',
                          'user_text_spec_factors',
                          'text_spec_factors',
                        ]),
                      ),
                    ],
                  ),
                ),
              ],
              const SizedBox(height: 10),
              AnamnesisObsidianOptionCard(
                label: 'None (I do not use any)',
                leadingIcon: Icons.block_rounded,
                isSelected: _substanceTypes.contains('None'),
                onTap: () {
                  _clearError();
                  setState(() {
                    _substanceTypes.clear();
                    _substanceTypes.add('None');
                    _substanceLastUse = null;
                    _substanceNotesController.clear();
                    _specTypesError = null;
                    _specLastUseError = null;
                  });
                  vault.removeAnamnesisKeys([
                    'substance_last_use',
                    'substance_notes',
                    'user_text_spec_factors',
                    'text_spec_factors',
                  ]);
                },
              ),
              const SizedBox(height: 10),
              AnamnesisObsidianOptionCard(
                label: 'Prefer not to answer',
                leadingIcon: Icons.visibility_off_outlined,
                isSelected: _substanceTypes.contains('Prefer not to say'),
                onTap: () {
                  _clearError();
                  setState(() {
                    _substanceTypes.clear();
                    _substanceTypes.add('Prefer not to say');
                    _substanceLastUse = null;
                    _substanceNotesController.clear();
                    _specTypesError = null;
                    _specLastUseError = null;
                  });
                  vault.removeAnamnesisKeys([
                    'substance_last_use',
                    'substance_notes',
                    'user_text_spec_factors',
                    'text_spec_factors',
                  ]);
                },
              ),
            ],
          ),
        ),
      ],
    );
  }

  void _handleSleepNext() {
    final vault = context.read<VaultService>();
    FocusScope.of(context).unfocus();

    if (_sleepDuration == null) {
      _triggerStage2InlineError(
        targetKey: _sleepDurationKey,
        applyError: () =>
            _sleepDurationError = AegisAnamnesisValidationLabels.selectOption,
      );
      return;
    }
    if (_sleepQuality == null) {
      _triggerStage2InlineError(
        targetKey: _sleepQualityKey,
        applyError: () =>
            _sleepQualityError = AegisAnamnesisValidationLabels.selectOption,
      );
      return;
    }
    if (_selectedSleepSymptoms.isEmpty) {
      _triggerStage2InlineError(
        targetKey: _sleepSymptomsKey,
        applyError: () =>
            _sleepSymptomsError = AegisAnamnesisValidationLabels.selectOption,
      );
      return;
    }
    if (_sleepSchedule == null) {
      _triggerStage2InlineError(
        targetKey: _sleepScheduleKey,
        applyError: () =>
            _sleepScheduleError = AegisAnamnesisValidationLabels.selectOption,
      );
      return;
    }

    setState(_clearStage2InlineErrors);
    _clearError();

    vault.saveAnamnesis('sleep_duration', _sleepDuration);
    vault.saveAnamnesis('sleep_quality', _sleepQuality);
    vault.saveAnamnesis('sleep_symptoms', _selectedSleepSymptoms.toList());
    vault.saveAnamnesis('sleep_schedule', _sleepSchedule);

    final note = _sleepNotesController.text.trim();
    if (note.isNotEmpty) {
      vault.saveAnamnesis('sleep_schedule_notes', note, userText: note);
      vault.saveAnamnesis('user_text_sleep', note);
    } else {
      vault.removeAnamnesisKeys([
        'sleep_schedule_notes',
        'user_text_sleep',
        'text_sleep',
      ]);
    }

    _nextPage();
  }

  Widget _stepSleep() {
    final vault = context.read<VaultService>();

    const durationOptions = [
      '< 5 hours',
      '5–6 hours',
      '7–8 hours',
      '8–9 hours',
      '> 9 hours',
    ];

    const qualityOptions = [
      'Great',
      'Schedule off',
      'Insomnia',
    ];

    const symptomOptions = [
      'Difficulty falling asleep',
      'Frequent nighttime awakenings',
      'Early morning awakening',
      'Daytime sleepiness / fatigue',
      'Snoring or breathing pauses',
      'None of the above',
    ];

    const scheduleOptions = [
      'Regular schedule',
      'Shift work / Night shifts',
      'Irregular / Jet lag',
    ];

    return AnamnesisObsidianStepContainer(
      title: 'Sleep',
      subtitle:
          '«Restorative sleep is essential for hormonal balance, cellular repair, and cardiovascular health.»',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('sleep_next_button'),
        label: 'NEXT',
        onPressed: _handleSleepNext,
      ),
      children: [
        AnamnesisSectionCard(
          key: _sleepDurationKey,
          title: 'Average sleep duration per night:',
          hasError: _sleepDurationError != null,
          errorText: _sleepDurationError,
          errorBadgeKey: const Key('sleep_duration_error_badge'),
          flashOnError: true,
          child: Wrap(
            spacing: 8,
            runSpacing: 8,
            children: durationOptions.map((opt) {
              return AnamnesisObsidianChip(
                label: opt,
                isSelected: _sleepDuration == opt,
                onTap: () => setState(() {
                  _sleepDuration = opt;
                  _sleepDurationError = null;
                }),
              );
            }).toList(),
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _sleepQualityKey,
          title: 'Overall sleep quality:',
          hasError: _sleepQualityError != null,
          errorText: _sleepQualityError,
          errorBadgeKey: const Key('sleep_quality_error_badge'),
          flashOnError: true,
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < qualityOptions.length; i++) ...[
                if (i > 0) const SizedBox(height: 10),
                AnamnesisObsidianOptionCard(
                  label: qualityOptions[i],
                  isSelected: _sleepQuality == qualityOptions[i],
                  onTap: () => setState(() {
                    _sleepQuality = qualityOptions[i];
                    _sleepQualityError = null;
                  }),
                ),
              ],
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _sleepSymptomsKey,
          title: 'Sleep symptoms / disturbances:',
          hasError: _sleepSymptomsError != null,
          errorText: _sleepSymptomsError,
          errorBadgeKey: const Key('sleep_symptoms_error_badge'),
          flashOnError: true,
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < symptomOptions.length; i++) ...[
                if (i > 0) const SizedBox(height: 10),
                AnamnesisObsidianOptionCard(
                  label: symptomOptions[i],
                  isSelected:
                      _selectedSleepSymptoms.contains(symptomOptions[i]),
                  onTap: () {
                    final sym = symptomOptions[i];
                    final isSel = _selectedSleepSymptoms.contains(sym);
                    setState(() {
                      _sleepSymptomsError = null;
                      if (sym == 'None of the above') {
                        _selectedSleepSymptoms.clear();
                        _selectedSleepSymptoms.add('None of the above');
                      } else {
                        _selectedSleepSymptoms.remove('None of the above');
                        if (isSel) {
                          _selectedSleepSymptoms.remove(sym);
                        } else {
                          _selectedSleepSymptoms.add(sym);
                        }
                      }
                    });
                  },
                ),
              ],
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _sleepScheduleKey,
          title: 'Sleep schedule regularity:',
          hasError: _sleepScheduleError != null,
          errorText: _sleepScheduleError,
          errorBadgeKey: const Key('sleep_schedule_error_badge'),
          flashOnError: true,
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < scheduleOptions.length; i++) ...[
                if (i > 0) const SizedBox(height: 10),
                AnamnesisObsidianOptionCard(
                  label: scheduleOptions[i],
                  isSelected: _sleepSchedule == scheduleOptions[i],
                  onTap: () => setState(() {
                    _sleepSchedule = scheduleOptions[i];
                    _sleepScheduleError = null;
                  }),
                ),
              ],
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          child: AnamnesisObsidianInputWell(
            key: const Key('sleep_notes_input'),
            controller: _sleepNotesController,
            caption: 'SLEEP NOTES OR COMMENTS (OPTIONAL)',
            hintText: 'Sleep notes or comments (optional)',
            showClearAction: true,
            onClear: () => _clearVaultTextKeysIfPresent(vault, [
              'sleep_schedule_notes',
              'user_text_sleep',
              'text_sleep',
            ]),
          ),
        ),
      ],
    );
  }

  Widget _stepDiet() {
    final vault = context.read<VaultService>();

    const dietTypeOptions = [
      'Mixed / Balanced diet',
      'Vegetarian',
      'Vegan',
      'Pescatarian',
      'Keto / Low-carb',
      'Mediterranean',
      'Special diet / Other',
    ];

    const mealOptions = ['1 meal', '2 meals', '3 meals', '4+ meals', 'Irregular'];
    const snackOptions = ['No snacks', '1–2 snacks', '3+ snacks'];

    const stapleOptions = [
      'Meat and poultry',
      'Fish and seafood',
      'Vegetables and greens',
      'Dairy products',
      'Eggs',
      'Grains and cereals',
      'Legumes and nuts',
      'Fruits and berries',
    ];

    const occasionalOptions = [
      'Sweets and desserts',
      'Fast food and fried foods',
      'Processed meats (sausages, bacon)',
      'Salty snacks (chips, crackers)',
      'Pastries and baked goods',
      'None of the above',
    ];

    const freqOptions = [
      'Rarely (< once a month)',
      '1–2 times a month',
      '1–2 times a week',
      '3–5 times a week',
      'Daily',
    ];

    return AnamnesisObsidianStepContainer(
      key: const Key('diet_step_container'),
      title: 'Your Diet',
      subtitle:
          'Your nutritional pattern directly influences metabolic rate, lipid panels, and microbiome resilience.',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('diet_next_button'),
        label: 'NEXT',
        onPressed: () {
          FocusScope.of(context).unfocus();
          if (_dietType == null) {
            _triggerStage3InlineError(
              targetKey: _dietTypeKey,
              applyError: () =>
                  _dietTypeError = 'Please select your primary diet pattern',
            );
            return;
          }
          if (_dietType == 'Special diet / Other' &&
              _dietCustomDetailsController.text.trim().isEmpty) {
            _triggerStage3InlineError(
              targetKey: _dietCustomKey,
              applyError: () =>
                  _dietCustomError = 'Please specify your diet details',
            );
            return;
          }
          if (_dietMealsPerDay == null) {
            _triggerStage3InlineError(
              targetKey: _dietMealsKey,
              applyError: () =>
                  _dietMealsError = 'Please select your daily meal frequency',
            );
            return;
          }
          if (_dietSnacksPerDay == null) {
            _triggerStage3InlineError(
              targetKey: _dietSnacksKey,
              applyError: () =>
                  _dietSnacksError = 'Please select your snack frequency',
            );
            return;
          }
          if (_dietStaples.isEmpty) {
            _triggerStage3InlineError(
              targetKey: _dietStaplesKey,
              applyError: () =>
                  _dietStaplesError = 'Please select at least one core staple',
            );
            return;
          }

          if (_dietType == 'Vegan') {
            final invalid = _dietStaples
                .where(
                  (s) => [
                    'Meat and poultry',
                    'Fish and seafood',
                    'Dairy products',
                    'Eggs',
                  ].contains(s),
                )
                .toList();
            if (invalid.isNotEmpty) {
              _triggerStage3InlineError(
                targetKey: _dietStaplesKey,
                applyError: () => _dietStaplesError =
                    'Vegan diet cannot include animal products: ${invalid.join(', ')}',
              );
              return;
            }
          } else if (_dietType == 'Vegetarian') {
            final invalid = _dietStaples
                .where(
                  (s) => ['Meat and poultry', 'Fish and seafood'].contains(s),
                )
                .toList();
            if (invalid.isNotEmpty) {
              _triggerStage3InlineError(
                targetKey: _dietStaplesKey,
                applyError: () => _dietStaplesError =
                    'Vegetarian diet cannot include: ${invalid.join(', ')}',
              );
              return;
            }
          } else if (_dietType == 'Pescatarian') {
            if (_dietStaples.contains('Meat and poultry')) {
              _triggerStage3InlineError(
                targetKey: _dietStaplesKey,
                applyError: () => _dietStaplesError =
                    'Pescatarian diet cannot include meat and poultry',
              );
              return;
            }
          }

          if (_hasExcludedFoods &&
              _excludedFoodsController.text.trim().isEmpty) {
            _triggerStage3InlineError(
              targetKey: _dietExcludedKey,
              applyError: () {
                _excludedFoodsCollapsed = false;
                _dietExcludedError =
                    'Please specify the foods you avoid or uncheck the excluded foods option';
              },
            );
            return;
          }

          if (_dietOccasionalFoods.isEmpty) {
            _triggerStage3InlineError(
              targetKey: _dietOccasionalKey,
              applyError: () => _dietOccasionalError =
                  'Please select occasional foods or «None of the above»',
            );
            return;
          }

          if (!_dietOccasionalFoods.contains('None of the above')) {
            for (final prod in _dietOccasionalFoods) {
              if (_dietFoodFrequencies[prod] == null ||
                  _dietFoodFrequencies[prod]!.isEmpty) {
                _triggerStage3InlineError(
                  targetKey: _dietOccasionalKey,
                  applyError: () {
                    _activeOccasionalFood = prod;
                    _dietOccasionalError =
                        'Please select consumption frequency for «$prod»';
                  },
                );
                return;
              }
            }
          }

          _clearError();
          setState(_clearStage3InlineErrors);

          vault.saveAnamnesis('diet_types', _dietType);
          if (_dietType == 'Special diet / Other') {
            vault.saveAnamnesis(
              'diet_custom_details',
              _dietCustomDetailsController.text.trim(),
            );
          } else {
            vault.removeAnamnesisKeys(['diet_custom_details']);
          }

          vault.saveAnamnesis('diet_meals_per_day', _dietMealsPerDay);
          vault.saveAnamnesis('diet_snacks_per_day', _dietSnacksPerDay);
          vault.saveAnamnesis('diet_staples', _dietStaples.toList());
          vault.saveAnamnesis(
            'diet_occasional_foods',
            _dietOccasionalFoods.toList(),
          );
          vault.saveAnamnesis('diet_food_frequencies', _dietFoodFrequencies);

          final excludedText = _excludedFoodsController.text.trim();
          if (_hasExcludedFoods && excludedText.isNotEmpty) {
            vault.saveAnamnesis('diet_excluded_foods_text', excludedText);
          } else {
            vault.removeAnamnesisKeys(['diet_excluded_foods_text']);
          }

          final dayDesc = _dietDayDescriptionController.text.trim();
          if (dayDesc.isNotEmpty) {
            vault.saveAnamnesis(
              'diet_day_description',
              dayDesc,
              userText: dayDesc,
            );
          } else {
            vault.removeAnamnesisKeys([
              'diet_day_description',
              'text_diet_day',
            ]);
          }

          vault.saveAnamnesis(
            'diet_habits',
            '$_dietMealsPerDay meals, $_dietSnacksPerDay snacks/day; ${_dietStaples.join(", ")}',
          );

          _nextPage();
        },
      ),
      children: [
        AnamnesisSectionCard(
          key: _dietTypeKey,
          title: 'Primary diet pattern:',
          hasError: _dietTypeError != null,
          errorText: _dietTypeError,
          errorBadgeKey: const Key('diet_type_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < dietTypeOptions.length; i++) ...[
                AnamnesisObsidianOptionCard(
                  label: dietTypeOptions[i],
                  isSelected: _dietType == dietTypeOptions[i],
                  onTap: () => setState(() {
                    final type = dietTypeOptions[i];
                    _dietType = type;
                    _dietTypeError = null;
                    _dietStaplesError = null;
                    if (type != 'Special diet / Other') {
                      _dietCustomError = null;
                    }
                    if (type == 'Vegan') {
                      _dietStaples.removeWhere(
                        (s) => [
                          'Meat and poultry',
                          'Fish and seafood',
                          'Dairy products',
                          'Eggs',
                        ].contains(s),
                      );
                    } else if (type == 'Vegetarian') {
                      _dietStaples.removeWhere(
                        (s) => [
                          'Meat and poultry',
                          'Fish and seafood',
                        ].contains(s),
                      );
                    } else if (type == 'Pescatarian') {
                      _dietStaples.removeWhere((s) => s == 'Meat and poultry');
                    }
                  }),
                ),
                if (i < dietTypeOptions.length - 1) const SizedBox(height: 10),
              ],
              if (_dietType == 'Special diet / Other') ...[
                const SizedBox(height: 8),
                AnamnesisArgonSubpanel(
                  headerTag: 'CUSTOM DIET DETAILS',
                  showConnectorStem: true,
                  child: AnamnesisInlineValidationBox(
                    key: _dietCustomKey,
                    hasError: _dietCustomError != null,
                    errorText: _dietCustomError,
                    errorBadgeKey: const Key('diet_custom_error_badge'),
                    padding: EdgeInsets.zero,
                    child: AnamnesisObsidianInputWell(
                      controller: _dietCustomDetailsController,
                      caption: 'SPECIFY DIET DETAILS (REQUIRED)',
                      hintText: 'Please specify your diet details (required)',
                      showClearAction: true,
                      hasError: _dietCustomError != null,
                      onChanged: (_) {
                        if (_dietCustomError != null) {
                          setState(() => _dietCustomError = null);
                        }
                      },
                      onClear: () => setState(() {
                        _dietCustomError = null;
                        _clearVaultTextKeysIfPresent(
                          vault,
                          ['diet_custom_details'],
                        );
                      }),
                    ),
                  ),
                ),
              ],
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _dietExcludedKey,
          hasError: _dietExcludedError != null,
          errorText: _dietExcludedError,
          errorBadgeKey: const Key('diet_excluded_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              InkWell(
                key: _dietExcludedHeaderKey,
                onTap: () {
                  setState(() {
                    _hasExcludedFoods = !_hasExcludedFoods;
                    _dietExcludedError = null;
                    if (!_hasExcludedFoods) {
                      _excludedFoodsCollapsed = false;
                      _excludedFoodsController.clear();
                    } else {
                      _excludedFoodsCollapsed = false;
                    }
                  });
                },
                borderRadius: BorderRadius.circular(10),
                child: Row(
                  children: [
                    Checkbox(
                      value: _hasExcludedFoods,
                      activeColor: AegisAnamnesisTokens.bioCyan,
                      checkColor: AegisAnamnesisTokens.ctaDarkText,
                      side: BorderSide(
                        color: _hasExcludedFoods
                            ? AegisAnamnesisTokens.bioCyan
                            : AegisAnamnesisTokens.textMuted,
                        width: 1.5,
                      ),
                      onChanged: (val) {
                        setState(() {
                          _hasExcludedFoods = val ?? false;
                          _dietExcludedError = null;
                          if (!_hasExcludedFoods) {
                            _excludedFoodsCollapsed = false;
                            _excludedFoodsController.clear();
                          } else {
                            _excludedFoodsCollapsed = false;
                          }
                        });
                      },
                    ),
                    const Expanded(
                      child: Text(
                        'I avoid specific foods or ingredients (allergies, intolerances)',
                        style: TextStyle(
                          color: AegisAnamnesisTokens.textPrimary,
                          fontSize: 14,
                          fontWeight: FontWeight.w500,
                        ),
                      ),
                    ),
                  ],
                ),
              ),
              AnimatedSize(
                duration: const Duration(milliseconds: 220),
                curve: Curves.easeOutCubic,
                alignment: Alignment.topCenter,
                child: !_hasExcludedFoods
                    ? const SizedBox.shrink()
                    : !_excludedFoodsCollapsed
                        ? AnamnesisArgonSubpanel(
                            headerTag: 'EXCLUDED FOODS',
                            showConnectorStem: true,
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.stretch,
                              children: [
                                AnamnesisObsidianInputWell(
                                  controller: _excludedFoodsController,
                                  hintText:
                                      'E.g., gluten, lactose, peanuts, shellfish',
                                  showClearAction: false,
                                  hasError: _dietExcludedError != null,
                                  onChanged: (_) => setState(() {
                                    _dietExcludedError = null;
                                  }),
                                ),
                                const SizedBox(height: 12),
                                AnamnesisObsidianSaveClearRow(
                                  saveLabel: 'Save and collapse',
                                  canSave: _excludedFoodsController.text
                                      .trim()
                                      .isNotEmpty,
                                  showClear:
                                      _excludedFoodsController.text.isNotEmpty,
                                  onClear: () {
                                    _excludedFoodsController.clear();
                                    _clearVaultTextKeysIfPresent(
                                      vault,
                                      ['diet_excluded_foods_text'],
                                    );
                                    setState(() {
                                      _dietExcludedError = null;
                                    });
                                  },
                                  onSave: () {
                                    FocusScope.of(context).unfocus();
                                    setState(() {
                                      _excludedFoodsCollapsed = true;
                                      _dietExcludedError = null;
                                    });
                                    _anchorCollapsedCardPostFrame(
                                      _dietExcludedHeaderKey,
                                    );
                                  },
                                ),
                              ],
                            ),
                          )
                        : Padding(
                            padding: const EdgeInsets.only(top: 10),
                            child: Container(
                              padding: const EdgeInsets.symmetric(
                                horizontal: 12,
                                vertical: 10,
                              ),
                              decoration: BoxDecoration(
                                borderRadius: BorderRadius.circular(12),
                                gradient: const LinearGradient(
                                  begin: Alignment.topLeft,
                                  end: Alignment.bottomRight,
                                  colors: [
                                    AegisAnamnesisTokens.glassSelectedStart,
                                    AegisAnamnesisTokens.glassSelectedEnd,
                                  ],
                                ),
                                border: Border.all(
                                  color: AegisAnamnesisTokens.argonBorder,
                                ),
                              ),
                              child: Row(
                                children: [
                                  const Icon(
                                    Icons.no_food_outlined,
                                    size: 16,
                                    color: AegisAnamnesisTokens.stepHeaderCyan,
                                  ),
                                  const SizedBox(width: 8),
                                  Expanded(
                                    child: Text(
                                      "Excluded: ${_excludedFoodsController.text.trim().isEmpty ? 'None specified' : _excludedFoodsController.text.trim()}",
                                      style: const TextStyle(
                                        color:
                                            AegisAnamnesisTokens.stepHeaderCyan,
                                        fontSize: 13,
                                        fontWeight: FontWeight.w500,
                                      ),
                                    ),
                                  ),
                                  const SizedBox(width: 8),
                                  InkWell(
                                    onTap: () => setState(() {
                                      _excludedFoodsCollapsed = false;
                                      _dietExcludedError = null;
                                    }),
                                    borderRadius: BorderRadius.circular(8),
                                    child: const Padding(
                                      padding: EdgeInsets.symmetric(
                                        horizontal: 6,
                                        vertical: 4,
                                      ),
                                      child: Row(
                                        mainAxisSize: MainAxisSize.min,
                                        children: [
                                          Icon(
                                            Icons.edit_outlined,
                                            size: 14,
                                            color: AegisAnamnesisTokens
                                                .secondaryCyan,
                                          ),
                                          SizedBox(width: 4),
                                          Text(
                                            'Edit / Expand',
                                            style: TextStyle(
                                              color: AegisAnamnesisTokens
                                                  .secondaryCyan,
                                              fontSize: 12.5,
                                              fontWeight: FontWeight.w600,
                                            ),
                                          ),
                                        ],
                                      ),
                                    ),
                                  ),
                                ],
                              ),
                            ),
                          ),
              ),
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _dietMealsKey,
          title: 'Main meals per day:',
          hasError: _dietMealsError != null,
          errorText: _dietMealsError,
          errorBadgeKey: const Key('diet_meals_error_badge'),
          child: Wrap(
            spacing: 8,
            runSpacing: 8,
            children: mealOptions.map((m) {
              return AnamnesisObsidianChip(
                label: m,
                isSelected: _dietMealsPerDay == m,
                onTap: () => setState(() {
                  _dietMealsPerDay = m;
                  _dietMealsError = null;
                }),
              );
            }).toList(),
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _dietSnacksKey,
          title: 'Snacks per day:',
          hasError: _dietSnacksError != null,
          errorText: _dietSnacksError,
          errorBadgeKey: const Key('diet_snacks_error_badge'),
          child: Wrap(
            spacing: 8,
            runSpacing: 8,
            children: snackOptions.map((s) {
              return AnamnesisObsidianChip(
                label: s,
                isSelected: _dietSnacksPerDay == s,
                onTap: () => setState(() {
                  _dietSnacksPerDay = s;
                  _dietSnacksError = null;
                }),
              );
            }).toList(),
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _dietStaplesKey,
          title: 'Core staples in your regular diet:',
          hasError: _dietStaplesError != null,
          errorText: _dietStaplesError,
          errorBadgeKey: const Key('diet_staples_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < stapleOptions.length; i++) ...[
                AnamnesisObsidianOptionCard(
                  label: stapleOptions[i],
                  isSelected: _dietStaples.contains(stapleOptions[i]),
                  onTap: () {
                    final staple = stapleOptions[i];
                    final isSel = _dietStaples.contains(staple);
                    if (!isSel) {
                      if (_dietType == 'Vegan' &&
                          [
                            'Meat and poultry',
                            'Fish and seafood',
                            'Dairy products',
                            'Eggs',
                          ].contains(staple)) {
                        _triggerStage3InlineError(
                          targetKey: _dietStaplesKey,
                          applyError: () => _dietStaplesError =
                              'Vegan diet is incompatible with animal products ($staple)',
                        );
                        return;
                      }
                      if (_dietType == 'Vegetarian' &&
                          ['Meat and poultry', 'Fish and seafood']
                              .contains(staple)) {
                        _triggerStage3InlineError(
                          targetKey: _dietStaplesKey,
                          applyError: () => _dietStaplesError =
                              'Vegetarian diet is incompatible with $staple',
                        );
                        return;
                      }
                      if (_dietType == 'Pescatarian' &&
                          staple == 'Meat and poultry') {
                        _triggerStage3InlineError(
                          targetKey: _dietStaplesKey,
                          applyError: () => _dietStaplesError =
                              'Pescatarian diet is incompatible with meat and poultry',
                        );
                        return;
                      }
                    }
                    _clearError();
                    setState(() {
                      _dietStaplesError = null;
                      if (isSel) {
                        _dietStaples.remove(staple);
                      } else {
                        _dietStaples.add(staple);
                      }
                    });
                  },
                ),
                if (i < stapleOptions.length - 1) const SizedBox(height: 10),
              ],
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _dietOccasionalKey,
          title: 'Occasional or indulgence foods:',
          hasError: _dietOccasionalError != null,
          errorText: _dietOccasionalError,
          errorBadgeKey: const Key('diet_occasional_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: occasionalOptions.map((prod) {
              if (prod == 'None of the above') {
                final isNoneSel =
                    _dietOccasionalFoods.contains('None of the above');
                return AnamnesisObsidianOptionCard(
                  label: prod,
                  isSelected: isNoneSel,
                  onTap: () => setState(() {
                    _dietOccasionalFoods.clear();
                    _dietFoodFrequencies.clear();
                    _activeOccasionalFood = null;
                    _dietOccasionalError = null;
                    if (!isNoneSel) {
                      _dietOccasionalFoods.add('None of the above');
                    }
                  }),
                );
              }

              final isSel = _dietOccasionalFoods.contains(prod);
              final isActive = _activeOccasionalFood == prod;
              final selectedFreq = _dietFoodFrequencies[prod];
              final itemKey = _dietOccasionalItemKeys.putIfAbsent(
                prod,
                () => GlobalKey(),
              );

              return AnamnesisObsidianMatryoshkaCard(
                key: itemKey,
                checkboxKey: ValueKey('occasional_checkbox_$prod'),
                label: prod,
                isSelected: isSel,
                isExpanded: isActive,
                collapsedSummary:
                    selectedFreq != null ? 'Frequency: $selectedFreq' : null,
                editLabel: 'Edit',
                expandedHeaderTag: 'CONSUMPTION FREQUENCY',
                onToggleCheckbox: () {
                  _clearError();
                  setState(() {
                    _dietOccasionalError = null;
                    _dietOccasionalFoods.remove('None of the above');
                    if (isSel) {
                      _dietOccasionalFoods.remove(prod);
                      _dietFoodFrequencies.remove(prod);
                      if (_activeOccasionalFood == prod) {
                        _activeOccasionalFood = null;
                      }
                    } else {
                      _dietOccasionalFoods.add(prod);
                      _activeOccasionalFood = prod;
                    }
                  });
                },
                onTapTitle: () {
                  _clearError();
                  final bool collapsingCurrent = isSel && isActive;
                  setState(() {
                    _dietOccasionalError = null;
                    _dietOccasionalFoods.remove('None of the above');
                    if (!isSel) {
                      _dietOccasionalFoods.add(prod);
                      _activeOccasionalFood = prod;
                    } else {
                      _activeOccasionalFood = isActive ? null : prod;
                    }
                  });
                  if (collapsingCurrent) {
                    _anchorCollapsedCardPostFrame(itemKey);
                  }
                },
                expandedChild: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    const Text(
                      'How often do you eat this?',
                      style: TextStyle(
                        color: AegisAnamnesisTokens.textPrimary,
                        fontSize: 13.5,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                    const SizedBox(height: 10),
                    Wrap(
                      spacing: 8,
                      runSpacing: 8,
                      children: freqOptions.map((freq) {
                        return AnamnesisObsidianChip(
                          label: freq,
                          isSelected: _dietFoodFrequencies[prod] == freq,
                          onTap: () {
                            setState(() {
                              _dietFoodFrequencies[prod] = freq;
                              _activeOccasionalFood = null;
                              _dietOccasionalError = null;
                            });
                            _anchorCollapsedCardPostFrame(itemKey);
                          },
                        );
                      }).toList(),
                    ),
                  ],
                ),
              );
            }).toList(),
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          child: AnamnesisObsidianInputWell(
            controller: _dietDayDescriptionController,
            caption: 'DAILY EATING NOTES (OPTIONAL)',
            hintText: 'Describe a typical day of eating (optional)',
            maxLines: 2,
            showClearAction: true,
            onClear: () => setState(() {
              _clearVaultTextKeysIfPresent(
                vault,
                ['diet_day_description', 'text_diet_day'],
              );
            }),
          ),
        ),
      ],
    );
  }

  Widget _stepDrinks() {
    final vault = context.read<VaultService>();

    const volumeOptions = [
      '< 1 liter',
      '1–1.5 liters',
      '1.5–2 liters',
      '2–2.5 liters',
      '> 2.5 liters',
    ];

    const drinkTypeOptions = [
      'Still water',
      'Sparkling water',
      'Coffee and coffee beverages',
      'Decaf coffee',
      'Black / Green tea',
      'Herbal tea / Infusions',
      'Sugary drinks / Sodas',
      'Energy drinks',
      'Fresh juices',
    ];

    const coffeeTypeOptions = [
      'Espresso / Black coffee',
      'Coffee with milk (Cappuccino, Latte)',
      'Sweet / Flavored coffee',
      'Instant coffee',
    ];

    const coffeeFreqOptions = [
      '1 cup a day',
      '2–3 cups a day',
      '4+ cups a day',
      'Occasional (few times a week)',
    ];

    const caffeineFreqOptions = [
      '1–2 servings a day',
      '3–4 servings a day',
      '5+ servings a day',
      'Occasional (few times a week)',
    ];

    final hasCoffee = _drinksTypes.contains('Coffee and coffee beverages');
    final hasCaffeinatedTeaOrEnergy =
        _drinksTypes.contains('Black / Green tea') ||
            _drinksTypes.contains('Energy drinks');

    return AnamnesisObsidianStepContainer(
      key: const Key('drinks_step_container'),
      title: 'Drinks & Hydration',
      subtitle:
          'Fluid balance and caffeine consumption impact renal filtration, blood pressure, and autonomic tone.',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('drinks_next_button'),
        label: 'NEXT',
        onPressed: () {
          FocusScope.of(context).unfocus();
          if (_drinksTotalVolume == null) {
            _triggerStage3InlineError(
              targetKey: _drinksVolumeKey,
              applyError: () => _drinksVolumeError =
                  'Please select your total daily fluid intake',
            );
            return;
          }
          if (_drinksTypes.isEmpty) {
            _triggerStage3InlineError(
              targetKey: _drinksTypesKey,
              applyError: () =>
                  _drinksTypesError = 'Please select at least one beverage type',
            );
            return;
          }

          if (hasCoffee) {
            if (_drinksCoffeeTypes.isEmpty) {
              _triggerStage3InlineError(
                targetKey: _drinksCoffeeKey,
                applyError: () {
                  _drinksCoffeeCollapsed = false;
                  _drinksCoffeeError = 'Please select at least one coffee type';
                },
              );
              return;
            }
            if (_drinksCoffeeFrequency == null) {
              _triggerStage3InlineError(
                targetKey: _drinksCoffeeKey,
                applyError: () {
                  _drinksCoffeeCollapsed = false;
                  _drinksCoffeeError = 'Please select your coffee frequency';
                },
              );
              return;
            }
          }

          _clearError();
          setState(_clearStage3InlineErrors);

          vault.saveAnamnesis('drinks_total_volume', _drinksTotalVolume);
          vault.saveAnamnesis('drinks_types', _drinksTypes.toList());

          if (hasCoffee) {
            vault.saveAnamnesis(
              'drinks_coffee_types',
              _drinksCoffeeTypes.toList(),
            );
            vault.saveAnamnesis(
              'drinks_coffee_frequency',
              _drinksCoffeeFrequency,
            );
          } else {
            vault.removeAnamnesisKeys([
              'drinks_coffee_types',
              'drinks_coffee_frequency',
            ]);
          }

          if (hasCaffeinatedTeaOrEnergy && _drinksCaffeineFrequency != null) {
            vault.saveAnamnesis(
              'drinks_caffeine_frequency',
              _drinksCaffeineFrequency,
            );
          } else {
            _drinksCaffeineFrequency = null;
            vault.removeAnamnesisKeys(['drinks_caffeine_frequency']);
          }

          final desc = _drinksDayDescriptionController.text.trim();
          if (desc.isNotEmpty) {
            vault.saveAnamnesis(
              'drinks_day_description',
              desc,
              userText: desc,
            );
            vault.saveAnamnesis('user_text_drinks', desc);
          } else {
            vault.removeAnamnesisKeys([
              'drinks_day_description',
              'user_text_drinks',
              'text_drinks',
            ]);
          }

          _nextPage();
        },
      ),
      children: [
        AnamnesisSectionCard(
          key: _drinksVolumeKey,
          title: 'Total daily fluid intake (excluding alcohol):',
          hasError: _drinksVolumeError != null,
          errorText: _drinksVolumeError,
          errorBadgeKey: const Key('drinks_volume_error_badge'),
          child: Wrap(
            spacing: 8,
            runSpacing: 8,
            children: volumeOptions.map((v) {
              return AnamnesisObsidianChip(
                label: v,
                isSelected: _drinksTotalVolume == v,
                onTap: () => setState(() {
                  _drinksTotalVolume = v;
                  _drinksVolumeError = null;
                }),
              );
            }).toList(),
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _drinksTypesKey,
          title: 'What beverages do you regularly drink?',
          hasError: _drinksTypesError != null,
          errorText: _drinksTypesError,
          errorBadgeKey: const Key('drinks_types_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < drinkTypeOptions.length; i++) ...[
                AnamnesisObsidianOptionCard(
                  label: drinkTypeOptions[i],
                  isSelected: _drinksTypes.contains(drinkTypeOptions[i]),
                  onTap: () {
                    final drink = drinkTypeOptions[i];
                    final isSel = _drinksTypes.contains(drink);
                    setState(() {
                      _drinksTypesError = null;
                      if (isSel) {
                        _drinksTypes.remove(drink);
                        if (drink == 'Coffee and coffee beverages') {
                          _drinksCoffeeTypes.clear();
                          _drinksCoffeeFrequency = null;
                          _drinksCoffeeCollapsed = false;
                          _drinksCoffeeError = null;
                        }
                        if (!_drinksTypes.contains('Black / Green tea') &&
                            !_drinksTypes.contains('Energy drinks')) {
                          _drinksCaffeineFrequency = null;
                        }
                      } else {
                        _drinksTypes.add(drink);
                        if (drink == 'Coffee and coffee beverages') {
                          _drinksCoffeeCollapsed = false;
                        }
                      }
                    });
                  },
                ),
                if (i < drinkTypeOptions.length - 1) const SizedBox(height: 10),
              ],
            ],
          ),
        ),
        if (hasCoffee) ...[
          const SizedBox(height: 12),
          AnamnesisInlineValidationBox(
            key: _drinksCoffeeKey,
            hasError: _drinksCoffeeError != null,
            errorText: _drinksCoffeeError,
            errorBadgeKey: const Key('drinks_coffee_error_badge'),
            padding: EdgeInsets.zero,
            child: AnimatedSize(
              duration: const Duration(milliseconds: 220),
              curve: Curves.easeOutCubic,
              alignment: Alignment.topCenter,
              child: !_drinksCoffeeCollapsed
                  ? AnamnesisArgonSubpanel(
                      headerTag: 'COFFEE DETAILS',
                      showConnectorStem: true,
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          const Row(
                            children: [
                              Icon(
                                Icons.coffee_rounded,
                                size: 16,
                                color: AegisAnamnesisTokens.stepHeaderCyan,
                              ),
                              SizedBox(width: 8),
                              Text(
                                'Coffee details',
                                style: TextStyle(
                                  color: AegisAnamnesisTokens.textPrimary,
                                  fontWeight: FontWeight.w700,
                                  fontSize: 14.5,
                                ),
                              ),
                            ],
                          ),
                          const SizedBox(height: 12),
                          const Text(
                            'Coffee types (select all that apply):',
                            style: TextStyle(
                              color: AegisAnamnesisTokens.textSecondary,
                              fontSize: 13,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                          const SizedBox(height: 8),
                          Wrap(
                            spacing: 8,
                            runSpacing: 8,
                            children: coffeeTypeOptions.map((cType) {
                              final isCTypeSel =
                                  _drinksCoffeeTypes.contains(cType);
                              return AnamnesisObsidianChip(
                                label: cType,
                                isSelected: isCTypeSel,
                                onTap: () => setState(() {
                                  _drinksCoffeeError = null;
                                  if (isCTypeSel) {
                                    _drinksCoffeeTypes.remove(cType);
                                  } else {
                                    _drinksCoffeeTypes.add(cType);
                                  }
                                }),
                              );
                            }).toList(),
                          ),
                          const SizedBox(height: 14),
                          const Text(
                            'Coffee consumption frequency:',
                            style: TextStyle(
                              color: AegisAnamnesisTokens.textSecondary,
                              fontSize: 13,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                          const SizedBox(height: 8),
                          Wrap(
                            spacing: 8,
                            runSpacing: 8,
                            children: coffeeFreqOptions.map((freq) {
                              return AnamnesisObsidianChip(
                                label: freq,
                                isSelected: _drinksCoffeeFrequency == freq,
                                onTap: () => setState(() {
                                  _drinksCoffeeFrequency = freq;
                                  _drinksCoffeeError = null;
                                }),
                              );
                            }).toList(),
                          ),
                          const SizedBox(height: 14),
                          AnamnesisObsidianSaveClearRow(
                            saveLabel: 'Save and collapse coffee details',
                            canSave: _drinksCoffeeTypes.isNotEmpty &&
                                _drinksCoffeeFrequency != null,
                            showClear: false,
                            onSave: () {
                              FocusScope.of(context).unfocus();
                              setState(() {
                                _drinksCoffeeCollapsed = true;
                                _drinksCoffeeError = null;
                              });
                              _anchorCollapsedCardPostFrame(
                                _drinksCoffeeHeaderKey,
                              );
                            },
                          ),
                        ],
                      ),
                    )
                  : Container(
                      key: _drinksCoffeeHeaderKey,
                      padding: const EdgeInsets.symmetric(
                        horizontal: 14,
                        vertical: 12,
                      ),
                      decoration: BoxDecoration(
                        borderRadius: BorderRadius.circular(14),
                        gradient: const LinearGradient(
                          begin: Alignment.topLeft,
                          end: Alignment.bottomRight,
                          colors: [
                            AegisAnamnesisTokens.glassSelectedStart,
                            AegisAnamnesisTokens.glassSelectedEnd,
                          ],
                        ),
                        border: Border.all(
                          color: AegisAnamnesisTokens.argonBorder,
                        ),
                      ),
                      child: Row(
                        children: [
                          const Icon(
                            Icons.coffee_rounded,
                            size: 16,
                            color: AegisAnamnesisTokens.stepHeaderCyan,
                          ),
                          const SizedBox(width: 8),
                          Expanded(
                            child: Text(
                              "Coffee: ${_drinksCoffeeTypes.join(', ')} (${_drinksCoffeeFrequency ?? 'No frequency'})",
                              style: const TextStyle(
                                color: AegisAnamnesisTokens.stepHeaderCyan,
                                fontSize: 13,
                                fontWeight: FontWeight.w500,
                              ),
                            ),
                          ),
                          const SizedBox(width: 8),
                          InkWell(
                            onTap: () => setState(() {
                              _drinksCoffeeCollapsed = false;
                              _drinksCoffeeError = null;
                            }),
                            borderRadius: BorderRadius.circular(8),
                            child: const Padding(
                              padding: EdgeInsets.symmetric(
                                horizontal: 6,
                                vertical: 4,
                              ),
                              child: Row(
                                mainAxisSize: MainAxisSize.min,
                                children: [
                                  Icon(
                                    Icons.edit_outlined,
                                    size: 14,
                                    color: AegisAnamnesisTokens.secondaryCyan,
                                  ),
                                  SizedBox(width: 4),
                                  Text(
                                    'Edit coffee details',
                                    style: TextStyle(
                                      color: AegisAnamnesisTokens.secondaryCyan,
                                      fontSize: 12.5,
                                      fontWeight: FontWeight.w600,
                                    ),
                                  ),
                                ],
                              ),
                            ),
                          ),
                        ],
                      ),
                    ),
            ),
          ),
        ],
        if (hasCaffeinatedTeaOrEnergy) ...[
          const SizedBox(height: 16),
          AnamnesisSectionCard(
            title: 'Tea / Energy drinks frequency (optional):',
            child: Wrap(
              spacing: 8,
              runSpacing: 8,
              children: caffeineFreqOptions.map((freq) {
                final isFreqSel = _drinksCaffeineFrequency == freq;
                return AnamnesisObsidianChip(
                  label: freq,
                  isSelected: isFreqSel,
                  onTap: () => setState(() {
                    _drinksCaffeineFrequency = isFreqSel ? null : freq;
                  }),
                );
              }).toList(),
            ),
          ),
        ],
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          child: AnamnesisObsidianInputWell(
            controller: _drinksDayDescriptionController,
            caption: 'HYDRATION NOTES (OPTIONAL)',
            hintText: 'Hydration notes or routine (optional)',
            maxLines: 2,
            showClearAction: true,
            onClear: () => setState(() {
              _clearVaultTextKeysIfPresent(
                vault,
                ['drinks_day_description', 'user_text_drinks', 'text_drinks'],
              );
            }),
          ),
        ),
      ],
    );
  }

  Widget _stepGISignals() {
    final vault = context.read<VaultService>();

    const symptomOptions = [
      'Bloating / Heaviness after meals',
      'Heartburn / Acid taste',
      'Abdominal pain',
      'Nausea / Vomiting',
      'Loose stools / Diarrhea',
      'Constipation',
      'Reduced appetite',
      'None of the above',
    ];

    const freqOptions = [
      'Less than once a month',
      '1–3 times a month',
      '1–3 times a week',
      '4–6 times a week',
      'Daily',
    ];

    const durationOptions = [
      'For the past few days',
      'For several weeks',
      'For several months',
      'For more than a year',
    ];

    return AnamnesisObsidianStepContainer(
      key: const Key('gi_step_container'),
      title: 'Digestion & Gastrointestinal Health',
      subtitle:
          'Select any digestive symptoms you experience occasionally or currently.',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('gi_next_button'),
        label: 'NEXT',
        onPressed: () async {
          FocusScope.of(context).unfocus();
          if (_giSymptoms.isEmpty) {
            _triggerStage3InlineError(
              targetKey: _giSymptomsKey,
              applyError: () => _giSymptomsError =
                  'Please select your digestive symptoms or «None of the above»',
            );
            return;
          }

          if (!_giSymptoms.contains('None of the above')) {
            for (final sym in _giSymptoms) {
              if (_giSymptomFrequencies[sym] == null ||
                  _giSymptomDurations[sym] == null) {
                _triggerStage3InlineError(
                  targetKey: _giSymptomsKey,
                  applyError: () {
                    _activeGiSymptom = sym;
                    _giSymptomsError =
                        'Please complete frequency and duration for «$sym»';
                  },
                );
                return;
              }
            }
          }

          _clearError();
          setState(_clearStage3InlineErrors);

          final detailsText = _giDetailsController.text.trim();

          final bool isNone = _giSymptoms.contains('None of the above');
          final String giSignals = isNone ? 'None' : _giSymptoms.join(', ');

          vault.saveAnamnesis(
            'gi_signals',
            giSignals,
            userText: detailsText,
          );
          vault.saveAnamnesis('gi_symptoms', _giSymptoms.toList());

          if (!isNone) {
            final Map<String, Map<String, String>> detailsMap = {};
            for (final sym in _giSymptoms) {
              detailsMap[sym] = {
                'frequency': _giSymptomFrequencies[sym]!,
                'duration': _giSymptomDurations[sym]!,
              };
            }
            vault.saveAnamnesis('gi_symptom_details', detailsMap);
          } else {
            vault.removeAnamnesisKeys(['gi_symptom_details']);
          }

          if (detailsText.isNotEmpty) {
            vault.saveAnamnesis(
              'user_text_gi_signals',
              detailsText,
              userText: detailsText,
            );
            vault.saveAnamnesis('text_gi_signals', detailsText);
          } else {
            vault.removeAnamnesisKeys([
              'user_text_gi_signals',
              'text_gi_signals',
            ]);
          }

          _nextPage();
        },
      ),
      children: [
        AnamnesisSectionCard(
          key: _giSymptomsKey,
          title: 'Digestive symptoms:',
          hasError: _giSymptomsError != null,
          errorText: _giSymptomsError,
          errorBadgeKey: const Key('gi_symptoms_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: symptomOptions.map((sym) {
              if (sym == 'None of the above') {
                final isNoneSel = _giSymptoms.contains('None of the above');
                return AnamnesisObsidianOptionCard(
                  label: sym,
                  isSelected: isNoneSel,
                  onTap: () => setState(() {
                    _giSymptomsError = null;
                    _giSymptoms.clear();
                    _giSymptomFrequencies.clear();
                    _giSymptomDurations.clear();
                    _activeGiSymptom = null;
                    if (!isNoneSel) {
                      _giSymptoms.add('None of the above');
                    }
                  }),
                );
              }

              final isSel = _giSymptoms.contains(sym);
              final isActive = _activeGiSymptom == sym;
              final chosenFreq = _giSymptomFrequencies[sym];
              final chosenDur = _giSymptomDurations[sym];
              final isComplete = chosenFreq != null && chosenDur != null;
              final itemKey = _giSymptomItemKeys.putIfAbsent(
                sym,
                () => GlobalKey(),
              );

              return AnamnesisObsidianMatryoshkaCard(
                key: itemKey,
                checkboxKey: ValueKey('gi_checkbox_$sym'),
                label: sym,
                isSelected: isSel,
                isExpanded: isActive,
                collapsedSummary: isComplete
                    ? 'Details: $chosenFreq, $chosenDur'
                    : 'Incomplete details: tap to complete',
                isSummaryIncomplete: !isComplete,
                editLabel: 'Edit',
                expandedHeaderTag: 'SYMPTOM DETAILS',
                onToggleCheckbox: () {
                  _clearError();
                  setState(() {
                    _giSymptomsError = null;
                    _giSymptoms.remove('None of the above');
                    if (isSel) {
                      _giSymptoms.remove(sym);
                      _giSymptomFrequencies.remove(sym);
                      _giSymptomDurations.remove(sym);
                      if (_activeGiSymptom == sym) _activeGiSymptom = null;
                    } else {
                      _giSymptoms.add(sym);
                      _activeGiSymptom = sym;
                    }
                  });
                },
                onTapTitle: () {
                  _clearError();
                  final bool collapsingCurrent = isSel && isActive;
                  setState(() {
                    _giSymptomsError = null;
                    _giSymptoms.remove('None of the above');
                    if (!isSel) {
                      _giSymptoms.add(sym);
                      _activeGiSymptom = sym;
                    } else {
                      _activeGiSymptom = isActive ? null : sym;
                    }
                  });
                  if (collapsingCurrent) {
                    _anchorCollapsedCardPostFrame(itemKey);
                  }
                },
                expandedChild: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Text(
                      'Details for: $sym',
                      style: const TextStyle(
                        color: AegisAnamnesisTokens.stepHeaderCyan,
                        fontWeight: FontWeight.w700,
                        fontSize: 13.5,
                      ),
                    ),
                    const SizedBox(height: 10),
                    const Text(
                      'How often does this happen?',
                      style: TextStyle(
                        color: AegisAnamnesisTokens.textSecondary,
                        fontSize: 13,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                    const SizedBox(height: 8),
                    Wrap(
                      spacing: 8,
                      runSpacing: 8,
                      children: freqOptions.map((f) {
                        return AnamnesisObsidianChip(
                          label: f,
                          isSelected: _giSymptomFrequencies[sym] == f,
                          onTap: () => setState(() {
                            _giSymptomFrequencies[sym] = f;
                            _giSymptomsError = null;
                          }),
                        );
                      }).toList(),
                    ),
                    const SizedBox(height: 14),
                    const Text(
                      'How long have you been experiencing this?',
                      style: TextStyle(
                        color: AegisAnamnesisTokens.textSecondary,
                        fontSize: 13,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                    const SizedBox(height: 8),
                    Wrap(
                      spacing: 8,
                      runSpacing: 8,
                      children: durationOptions.map((d) {
                        return AnamnesisObsidianChip(
                          label: d,
                          isSelected: _giSymptomDurations[sym] == d,
                          onTap: () => setState(() {
                            _giSymptomDurations[sym] = d;
                            _giSymptomsError = null;
                          }),
                        );
                      }).toList(),
                    ),
                    const SizedBox(height: 14),
                    AnamnesisObsidianSaveClearRow(
                      saveLabel: 'Save and collapse',
                      canSave: _giSymptomFrequencies[sym] != null &&
                          _giSymptomDurations[sym] != null,
                      showClear: false,
                      onSave: () {
                        FocusScope.of(context).unfocus();
                        setState(() {
                          _activeGiSymptom = null;
                          _giSymptomsError = null;
                        });
                        _anchorCollapsedCardPostFrame(itemKey);
                      },
                    ),
                  ],
                ),
              );
            }).toList(),
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          title: 'Additional details (optional)',
          child: AnamnesisObsidianInputWell(
            controller: _giDetailsController,
            hintText:
                'For example: stomach discomfort after certain foods, heartburn at night, or bloating after dairy products.',
            maxLines: 2,
            showClearAction: true,
            onClear: () => setState(() {
              _clearVaultTextKeysIfPresent(
                vault,
                ['user_text_gi_signals', 'text_gi_signals'],
              );
            }),
          ),
        ),
      ],
    );
  }

  Widget _stepWorkMode() {
    final vault = context.read<VaultService>();

    const activityOptions = [
      'Mostly sitting',
      'Standing or walking',
      'Heavy physical work',
      'A mix of activities',
    ];

    const scheduleOptions = [
      'Regular daytime schedule',
      'Shift work',
      'Mostly night shifts',
      'Irregular schedule',
      'Not currently working or studying',
    ];

    const stressOptions = [
      'Low',
      'Moderate',
      'High',
    ];

    return AnamnesisObsidianStepContainer(
      key: const Key('work_step_container'),
      title: 'Work & Daily Routine',
      subtitle:
          'Your daily environment and occupational stress significantly affect muscular load and circadian rhythm.',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('work_next_button'),
        label: 'NEXT',
        onPressed: () {
          FocusScope.of(context).unfocus();
          if (_workActivity == null) {
            _triggerStage3InlineError(
              targetKey: _workActivityKey,
              applyError: () => _workActivityError =
                  'Please select how you spend most of your day',
            );
            return;
          }
          if (_workSchedule == null) {
            _triggerStage3InlineError(
              targetKey: _workScheduleKey,
              applyError: () =>
                  _workScheduleError = 'Please select your usual schedule',
            );
            return;
          }
          if (_workStress == null) {
            _triggerStage3InlineError(
              targetKey: _workStressKey,
              applyError: () =>
                  _workStressError = 'Please rate your daily stress level',
            );
            return;
          }

          _clearError();
          setState(_clearStage3InlineErrors);

          vault.saveAnamnesis('work_type', _workActivity);
          vault.saveAnamnesis('work_schedule', _workSchedule);
          vault.saveAnamnesis('work_stress', _workStress);

          final occ = _workOccupationController.text.trim();
          if (occ.isNotEmpty) {
            vault.saveAnamnesis('work_occupation', occ);
          } else {
            vault.removeAnamnesisKeys(['work_occupation']);
          }

          final notes = _workNotesController.text.trim();
          if (notes.isNotEmpty) {
            vault.saveAnamnesis('user_text_work', notes, userText: notes);
            vault.saveAnamnesis('text_work', notes);
          } else {
            vault.removeAnamnesisKeys(['user_text_work', 'text_work']);
          }

          _nextPage();
        },
      ),
      children: [
        AnamnesisSectionCard(
          title: 'What is your occupation or profession? (optional)',
          child: AnamnesisObsidianInputWell(
            controller: _workOccupationController,
            hintText:
                'e.g. Software developer, teacher, driver, student, retired',
            showClearAction: true,
            onClear: () => setState(() {
              _clearVaultTextKeysIfPresent(vault, ['work_occupation']);
            }),
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _workActivityKey,
          title: 'How do you spend most of your day?',
          hasError: _workActivityError != null,
          errorText: _workActivityError,
          errorBadgeKey: const Key('work_activity_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < activityOptions.length; i++) ...[
                AnamnesisObsidianOptionCard(
                  label: activityOptions[i],
                  isSelected: _workActivity == activityOptions[i],
                  onTap: () => setState(() {
                    _workActivity = activityOptions[i];
                    _workActivityError = null;
                  }),
                ),
                if (i < activityOptions.length - 1) const SizedBox(height: 10),
              ],
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _workScheduleKey,
          title: 'What is your usual schedule?',
          hasError: _workScheduleError != null,
          errorText: _workScheduleError,
          errorBadgeKey: const Key('work_schedule_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < scheduleOptions.length; i++) ...[
                AnamnesisObsidianOptionCard(
                  label: scheduleOptions[i],
                  isSelected: _workSchedule == scheduleOptions[i],
                  onTap: () => setState(() {
                    _workSchedule = scheduleOptions[i];
                    _workScheduleError = null;
                  }),
                ),
                if (i < scheduleOptions.length - 1) const SizedBox(height: 10),
              ],
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          key: _workStressKey,
          title: 'How would you rate your daily stress?',
          hasError: _workStressError != null,
          errorText: _workStressError,
          errorBadgeKey: const Key('work_stress_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < stressOptions.length; i++) ...[
                AnamnesisObsidianOptionCard(
                  label: stressOptions[i],
                  isSelected: _workStress == stressOptions[i],
                  onTap: () => setState(() {
                    _workStress = stressOptions[i];
                    _workStressError = null;
                  }),
                ),
                if (i < stressOptions.length - 1) const SizedBox(height: 10),
              ],
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          title: 'Additional details (optional)',
          child: AnamnesisObsidianInputWell(
            controller: _workNotesController,
            hintText:
                'e.g. I work remotely and sit for about 9 hours a day. Some weeks involve night shifts.',
            maxLines: 2,
            showClearAction: true,
            onClear: () => setState(() {
              _clearVaultTextKeysIfPresent(
                vault,
                ['user_text_work', 'text_work'],
              );
            }),
          ),
        ),
      ],
    );
  }

  Widget _stepSport() {
    final vault = context.read<VaultService>();

    const sportLevelOptions = [
      'Almost no physical activity',
      'Light activity — walking, daily tasks',
      'Moderate — regular movement or exercise',
      'High — intense exercise or training',
    ];

    const daysOptions = [
      '1 day',
      '2 days',
      '3–4 days',
      '5–7 days',
    ];

    const durationOptions = [
      'Less than 30 minutes',
      '30–60 minutes',
      'More than 60 minutes',
    ];

    const activityOptions = [
      'Walking',
      'Running / Cardio',
      'Strength training',
      'Swimming',
      'Cycling',
      'Dancing',
      'Team sports',
      'Yoga / Stretching',
      'Other',
    ];

    final isAlmostNoActivity = _sportLevel == 'Almost no physical activity';
    final hasSportActive = _sportLevel != null && !isAlmostNoActivity;

    return AnamnesisObsidianStepContainer(
      key: const Key('sport_step_container'),
      title: 'Physical Activity',
      subtitle:
          'Regular movement supports cardiovascular reserve, insulin sensitivity, and musculoskeletal health.',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('sport_next_button'),
        label: 'NEXT',
        onPressed: () {
          FocusScope.of(context).unfocus();
          if (_sportLevel == null) {
            _triggerStage3InlineError(
              targetKey: _sportLevelKey,
              applyError: () => _sportLevelError =
                  'Please select your physical activity level',
            );
            return;
          }

          if (hasSportActive) {
            if (_activityDaysPerWeek == null) {
              _triggerStage3InlineError(
                targetKey: _sportDaysKey,
                applyError: () => _sportDaysError =
                    'Please select how many days per week you are active',
              );
              return;
            }
            if (_activityDurationMinutes == null) {
              _triggerStage3InlineError(
                targetKey: _sportDurationKey,
                applyError: () => _sportDurationError =
                    'Please select how long your activity usually lasts',
              );
              return;
            }
            if (_activityTypes.isEmpty) {
              _triggerStage3InlineError(
                targetKey: _sportTypesKey,
                applyError: () =>
                    _sportTypesError = 'Please select at least one activity type',
              );
              return;
            }
            if (_activityTypes.contains('Other') &&
                _activityOtherController.text.trim().isEmpty) {
              _triggerStage3InlineError(
                targetKey: _sportOtherKey,
                applyError: () => _sportOtherError =
                    'Please specify your activity for «Other»',
              );
              return;
            }
          }

          _clearError();
          setState(_clearStage3InlineErrors);

          vault.saveAnamnesis('sport_level', _sportLevel);

          if (hasSportActive) {
            vault.saveAnamnesis(
              'activity_days_per_week',
              _activityDaysPerWeek,
            );
            vault.saveAnamnesis(
              'activity_duration_minutes',
              _activityDurationMinutes,
            );
            vault.saveAnamnesis('activity_types', _activityTypes.toList());
            if (_activityTypes.contains('Other')) {
              vault.saveAnamnesis(
                'activity_other_details',
                _activityOtherController.text.trim(),
              );
            } else {
              vault.removeAnamnesisKeys(['activity_other_details']);
            }
          } else {
            vault.removeAnamnesisKeys([
              'activity_days_per_week',
              'activity_duration_minutes',
              'activity_types',
              'activity_other_details',
            ]);
          }

          final notes = _activityNotesController.text.trim();
          if (notes.isNotEmpty) {
            vault.saveAnamnesis('user_text_sport', notes, userText: notes);
            vault.saveAnamnesis('text_sport', notes);
          } else {
            vault.removeAnamnesisKeys(['user_text_sport', 'text_sport']);
          }

          _nextPage();
        },
      ),
      children: [
        AnamnesisSectionCard(
          key: _sportLevelKey,
          title: 'How would you describe your physical activity outside work?',
          hasError: _sportLevelError != null,
          errorText: _sportLevelError,
          errorBadgeKey: const Key('sport_level_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < sportLevelOptions.length; i++) ...[
                AnamnesisObsidianOptionCard(
                  label: sportLevelOptions[i],
                  isSelected: _sportLevel == sportLevelOptions[i],
                  onTap: () => setState(() {
                    final opt = sportLevelOptions[i];
                    _sportLevel = opt;
                    _sportLevelError = null;
                    if (opt == 'Almost no physical activity') {
                      _activityDaysPerWeek = null;
                      _activityDurationMinutes = null;
                      _activityTypes.clear();
                      _activityOtherController.clear();
                      _sportDaysError = null;
                      _sportDurationError = null;
                      _sportTypesError = null;
                      _sportOtherError = null;
                    }
                  }),
                ),
                if (i < sportLevelOptions.length - 1)
                  const SizedBox(height: 10),
              ],
            ],
          ),
        ),
        if (hasSportActive) ...[
          const SizedBox(height: 16),
          AnamnesisSectionCard(
            key: _sportDaysKey,
            title: 'How many days per week are you usually active?',
            hasError: _sportDaysError != null,
            errorText: _sportDaysError,
            errorBadgeKey: const Key('sport_days_error_badge'),
            child: Wrap(
              spacing: 8,
              runSpacing: 8,
              children: daysOptions.map((d) {
                return AnamnesisObsidianChip(
                  label: d,
                  isSelected: _activityDaysPerWeek == d,
                  onTap: () => setState(() {
                    _activityDaysPerWeek = d;
                    _sportDaysError = null;
                  }),
                );
              }).toList(),
            ),
          ),
          const SizedBox(height: 16),
          AnamnesisSectionCard(
            key: _sportDurationKey,
            title: 'How long does your activity usually last on those days?',
            hasError: _sportDurationError != null,
            errorText: _sportDurationError,
            errorBadgeKey: const Key('sport_duration_error_badge'),
            child: Wrap(
              spacing: 8,
              runSpacing: 8,
              children: durationOptions.map((d) {
                return AnamnesisObsidianChip(
                  label: d,
                  isSelected: _activityDurationMinutes == d,
                  onTap: () => setState(() {
                    _activityDurationMinutes = d;
                    _sportDurationError = null;
                  }),
                );
              }).toList(),
            ),
          ),
          const SizedBox(height: 16),
          AnamnesisSectionCard(
            key: _sportTypesKey,
            title: 'What activities do you do? (select all that apply)',
            hasError: _sportTypesError != null,
            errorText: _sportTypesError,
            errorBadgeKey: const Key('sport_types_error_badge'),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                for (int i = 0; i < activityOptions.length; i++) ...[
                  AnamnesisObsidianOptionCard(
                    label: activityOptions[i],
                    isSelected: _activityTypes.contains(activityOptions[i]),
                    onTap: () {
                      final act = activityOptions[i];
                      final isSel = _activityTypes.contains(act);
                      setState(() {
                        _sportTypesError = null;
                        if (isSel) {
                          _activityTypes.remove(act);
                          if (act == 'Other') {
                            _activityOtherController.clear();
                            _sportOtherError = null;
                          }
                        } else {
                          _activityTypes.add(act);
                        }
                      });
                    },
                  ),
                  if (i < activityOptions.length - 1)
                    const SizedBox(height: 10),
                ],
                if (_activityTypes.contains('Other')) ...[
                  const SizedBox(height: 8),
                  AnamnesisArgonSubpanel(
                    headerTag: 'CUSTOM ACTIVITY',
                    showConnectorStem: true,
                    child: AnamnesisInlineValidationBox(
                      key: _sportOtherKey,
                      hasError: _sportOtherError != null,
                      errorText: _sportOtherError,
                      errorBadgeKey: const Key('sport_other_error_badge'),
                      padding: EdgeInsets.zero,
                      child: AnamnesisObsidianInputWell(
                        controller: _activityOtherController,
                        caption: 'PLEASE SPECIFY YOUR ACTIVITY',
                        hintText: 'e.g. Martial arts, climbing, Pilates',
                        showClearAction: true,
                        hasError: _sportOtherError != null,
                        onChanged: (_) {
                          if (_sportOtherError != null) {
                            setState(() => _sportOtherError = null);
                          }
                        },
                        onClear: () => setState(() {
                          _sportOtherError = null;
                          _clearVaultTextKeysIfPresent(
                            vault,
                            ['activity_other_details'],
                          );
                        }),
                      ),
                    ),
                  ),
                ],
              ],
            ),
          ),
        ],
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          title: 'Tell us a little more about your activity (optional)',
          child: AnamnesisObsidianInputWell(
            controller: _activityNotesController,
            hintText:
                'e.g. I used to go to the gym, but stopped two months ago. Now I mostly stay at home and walk occasionally.',
            maxLines: 2,
            showClearAction: true,
            onClear: () => setState(() {
              _clearVaultTextKeysIfPresent(
                vault,
                ['user_text_sport', 'text_sport'],
              );
            }),
          ),
        ),
      ],
    );
  }

  Widget _stepChronic() {
    final vault = context.read<VaultService>();

    const conditionCategories = [
      'Heart or blood pressure conditions',
      'Diabetes or blood sugar disorders',
      'Thyroid or hormonal conditions',
      'Asthma or chronic respiratory conditions',
      'Allergies or chronic skin conditions',
      'Chronic digestive conditions',
      'Kidney or urinary conditions',
      'Joint, spine or musculoskeletal conditions',
      'Neurological conditions',
      'Cancer or oncological history',
      'Mental health conditions',
      'Other diagnosed conditions',
      'No diagnosed chronic conditions',
      "Not sure / Haven't been evaluated",
    ];

    const diagnosisHints = <String, String>{
      'Heart or blood pressure conditions': 'e.g. Arterial hypertension, congenital heart defect, arrhythmia',
      'Diabetes or blood sugar disorders': 'e.g. Type 1 diabetes, type 2 diabetes, prediabetes',
      'Thyroid or hormonal conditions': "e.g. Hypothyroidism, Hashimoto's thyroiditis, hyperthyroidism",
      'Asthma or chronic respiratory conditions': 'e.g. Bronchial asthma, COPD, chronic bronchitis',
      'Allergies or chronic skin conditions': 'e.g. Atopic dermatitis, allergic rhinitis, chronic eczema',
      'Chronic digestive conditions': 'e.g. Gastritis, GERD, inflammatory bowel disease',
      'Kidney or urinary conditions': 'e.g. Chronic kidney disease, recurrent kidney stones',
      'Joint, spine or musculoskeletal conditions': 'e.g. Lumbar disc herniation, scoliosis, rheumatoid arthritis',
      'Neurological conditions': 'e.g. Migraine, epilepsy, peripheral neuropathy',
      'Cancer or oncological history': 'e.g. Breast cancer, colorectal cancer, lymphoma',
      'Mental health conditions': 'e.g. Depression, anxiety disorder, bipolar disorder',
      'Other diagnosed conditions': 'e.g. Specify your diagnosed condition',
    };

    const symptomHints = <String, String>{
      'Heart or blood pressure conditions': 'e.g. Occasional palpitations or shortness of breath',
      'Diabetes or blood sugar disorders': 'e.g. Blood sugar fluctuations or increased thirst',
      'Thyroid or hormonal conditions': 'e.g. Fatigue, temperature sensitivity, or weight changes',
      'Asthma or chronic respiratory conditions': 'e.g. Occasional wheezing or shortness of breath',
      'Allergies or chronic skin conditions': 'e.g. Seasonal sneezing, itching, or skin flare-ups',
      'Chronic digestive conditions': 'e.g. Heartburn after meals',
      'Kidney or urinary conditions': 'e.g. Flank discomfort or changes in urination',
      'Joint, spine or musculoskeletal conditions': 'e.g. Lower back pain after sitting for a long time',
      'Neurological conditions': 'e.g. Recurring headaches or tingling sensations',
      'Cancer or oncological history': 'e.g. Ongoing fatigue or post-treatment sensitivity',
      'Mental health conditions': 'e.g. Periods of low mood, tension, or poor sleep',
      'Other diagnosed conditions': 'e.g. Describe any current symptoms you notice',
    };

    const statusOptions = [
      'Ongoing / Still present',
      'Controlled or stable',
      'In remission (if applicable)',
      'Previously diagnosed, no current symptoms',
      'Not sure',
    ];

    const oncoStatusOptions = [
      'Remission',
      'Newly diagnosed',
      'Active treatment',
      'Relapse',
    ];

    const bothersOptions = [
      "No, it doesn't currently bother me",
      'Yes, I occasionally experience symptoms',
      'Yes, I frequently experience symptoms',
      'Not sure',
    ];

    bool isNegativeCategory(String c) =>
        c == 'No diagnosed chronic conditions' || c == "Not sure / Haven't been evaluated";

    bool isCategoryComplete(String cat) {
      final d = _chronicConditionDetails[cat];
      if (d == null) return false;
      final diag = ((_chronicDiagnosisControllers[cat]?.text ?? d['diagnosis']) ?? '').trim();
      final status = (d['current_status'] ?? '').trim();
      final bothers = (d['currently_bothers'] ?? '').trim();
      if (diag.isEmpty || status.isEmpty || bothers.isEmpty) return false;
      if (cat == 'Cancer or oncological history') {
        final onco = (d['onco_status'] ?? '').trim();
        if (onco.isEmpty) return false;
      }
      return true;
    }

    return AnamnesisObsidianStepContainer(
      key: const Key('chronic_step_container'),
      title: 'Chronic Conditions & Medical History',
      subtitle:
          'Have you ever been diagnosed with any of the following conditions by a healthcare professional?',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('chronic_next_button'),
        label: 'NEXT',
        onPressed: () {
          FocusScope.of(context).unfocus();
          if (_chronicCategories.isEmpty) {
            _triggerStage4InlineError(
              targetKey: _chronicKey,
              applyError: () => _chronicError =
                  'Please select at least one option or «No diagnosed chronic conditions»',
            );
            return;
          }

          final hasNegative = _chronicCategories.any(isNegativeCategory);
          if (hasNegative) {
            _clearError();
            setState(_clearStage4InlineErrors);
            vault.saveAnamnesis('chronic_categories', _chronicCategories.toList());
            vault.removeAnamnesisKeys(['chronic_condition_details', 'onco_status']);
            vault.saveAnamnesis('chronic_diseases', _chronicCategories.first);
          } else {
            for (final cat in _chronicCategories) {
              final map = _chronicConditionDetails[cat];
              final diagText =
                  _chronicDiagnosisControllers[cat]?.text.trim() ?? (map?['diagnosis'] ?? '').trim();
              if (diagText.isEmpty) {
                _triggerStage4InlineError(
                  targetKey: _chronicKey,
                  applyError: () {
                    _activeChronicCategory = cat;
                    _chronicError = 'Please enter the diagnosed condition for «$cat»';
                  },
                );
                return;
              }
              if (map != null) {
                map['diagnosis'] = diagText;
                final whenText = _chronicWhenControllers[cat]?.text.trim() ?? '';
                if (whenText.isNotEmpty) {
                  map['diagnosed_when'] = whenText;
                } else {
                  map.remove('diagnosed_when');
                }
              }
              if (!isCategoryComplete(cat)) {
                _triggerStage4InlineError(
                  targetKey: _chronicKey,
                  applyError: () {
                    _activeChronicCategory = cat;
                    _chronicError = 'Please complete all required details for «$cat»';
                  },
                );
                return;
              }
            }

            final cleanDetails = <String, Map<String, String>>{};
            final summaryParts = <String>[];
            String? resolvedOncoStatus;

            for (final cat in _chronicCategories) {
              final src = _chronicConditionDetails[cat]!;
              final cleaned = Map<String, String>.from(src);
              final bothers = cleaned['currently_bothers'];
              if (bothers == "No, it doesn't currently bother me" || bothers == 'Not sure') {
                cleaned.remove('current_symptoms_text');
              }
              cleanDetails[cat] = cleaned;
              summaryParts.add("$cat (${cleaned['diagnosis']})");
              if (cat == 'Cancer or oncological history') {
                resolvedOncoStatus = cleaned['onco_status'];
              }
            }

            _clearError();
            setState(_clearStage4InlineErrors);
            vault.saveAnamnesis('chronic_categories', _chronicCategories.toList());
            vault.saveAnamnesis('chronic_condition_details', cleanDetails);
            vault.saveAnamnesis(
              'chronic_diseases',
              _clampSummary(summaryParts.join(', '), maxLen: 1024),
            );
            if (resolvedOncoStatus != null) {
              vault.saveAnamnesis('onco_status', resolvedOncoStatus);
            } else {
              vault.removeAnamnesisKeys(['onco_status']);
            }
          }

          final notes = _chronicNotesController.text.trim();
          if (notes.isNotEmpty) {
            vault.saveAnamnesis('user_text_chronic_diseases', notes, userText: notes);
            vault.saveAnamnesis('text_chronic_diseases', notes);
          } else {
            vault.removeAnamnesisKeys(['user_text_chronic_diseases', 'text_chronic_diseases']);
          }

          _nextPage();
        },
      ),
      children: [
        AnamnesisSectionCard(
          key: _chronicKey,
          hasError: _chronicError != null,
          errorText: _chronicError,
          errorBadgeKey: const Key('chronic_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < conditionCategories.length; i++)
                Builder(
                  builder: (_) {
                    final cat = conditionCategories[i];
                    if (isNegativeCategory(cat)) {
                      final isSel = _chronicCategories.contains(cat);
                      return Padding(
                        padding: EdgeInsets.only(
                          bottom: i < conditionCategories.length - 1 ? 10 : 0,
                        ),
                        child: AnamnesisObsidianOptionCard(
                          label: cat,
                          isSelected: isSel,
                          onTap: () {
                            _clearError();
                            setState(() {
                              _chronicError = null;
                              for (final existing in _chronicCategories.toList()) {
                                _clearChronicCategoryControllers(existing);
                              }
                              _chronicCategories.clear();
                              _chronicConditionDetails.clear();
                              _activeChronicCategory = null;
                              if (!isSel) {
                                _chronicCategories.add(cat);
                              }
                            });
                          },
                        ),
                      );
                    }

                    final isSel = _chronicCategories.contains(cat);
                    final isActive = _activeChronicCategory == cat;
                    final isComplete = isCategoryComplete(cat);
                    final detail = _chronicConditionDetails[cat] ?? {};
                    final diagName = (detail['diagnosis'] ?? '').trim();
                    final curStatus = (detail['current_status'] ?? '').trim();

                    final diagCtrl = _getMapController(_chronicDiagnosisControllers, cat);
                    final whenCtrl = _getMapController(_chronicWhenControllers, cat);
                    final symCtrl = _getMapController(_chronicSymptomsControllers, cat);
                    final chosenBothers = detail['currently_bothers'];
                    final showSymptomField =
                        chosenBothers == 'Yes, I occasionally experience symptoms' ||
                            chosenBothers == 'Yes, I frequently experience symptoms';
                    final itemKey = _chronicCategoryItemKeys.putIfAbsent(
                      cat,
                      () => GlobalKey(),
                    );

                    return AnamnesisObsidianMatryoshkaCard(
                      key: itemKey,
                      checkboxKey: ValueKey('chronic_checkbox_$cat'),
                      label: cat,
                      isSelected: isSel,
                      isExpanded: isActive,
                      collapsedSummary: isComplete
                          ? '$diagName • $curStatus'
                          : 'Incomplete details: tap to complete',
                      isSummaryIncomplete: !isComplete,
                      editLabel: 'Edit',
                      expandedHeaderTag: 'CONDITION DETAILS',
                      onToggleCheckbox: () {
                        _clearError();
                        setState(() {
                          _chronicError = null;
                          _chronicCategories.remove('No diagnosed chronic conditions');
                          _chronicCategories.remove("Not sure / Haven't been evaluated");
                          if (isSel) {
                            _chronicCategories.remove(cat);
                            _chronicConditionDetails.remove(cat);
                            _clearChronicCategoryControllers(cat);
                            if (_activeChronicCategory == cat) {
                              _activeChronicCategory = null;
                            }
                          } else {
                            _chronicCategories.add(cat);
                            _chronicConditionDetails[cat] ??= {};
                            _activeChronicCategory = cat;
                          }
                        });
                      },
                      onTapTitle: () {
                        _clearError();
                        final bool collapsingCurrent = isSel && isActive;
                        setState(() {
                          _chronicError = null;
                          _chronicCategories.remove('No diagnosed chronic conditions');
                          _chronicCategories.remove("Not sure / Haven't been evaluated");
                          if (!isSel) {
                            _chronicCategories.add(cat);
                            _chronicConditionDetails[cat] ??= {};
                            _activeChronicCategory = cat;
                          } else {
                            _activeChronicCategory = isActive ? null : cat;
                          }
                        });
                        if (collapsingCurrent) {
                          _anchorCollapsedCardPostFrame(itemKey);
                        }
                      },
                      expandedChild: Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          Text(
                            'Details for: $cat',
                            style: const TextStyle(
                              color: AegisAnamnesisTokens.stepHeaderCyan,
                              fontWeight: FontWeight.w700,
                              fontSize: 13.5,
                            ),
                          ),
                          const SizedBox(height: 12),
                          AnamnesisObsidianInputWell(
                            controller: diagCtrl,
                            caption: 'WHAT CONDITION WERE YOU DIAGNOSED WITH?',
                            hintText:
                                diagnosisHints[cat] ?? 'e.g. Specify your diagnosed condition',
                            showClearAction: true,
                            onChanged: (val) => setState(() {
                              _chronicError = null;
                              _chronicConditionDetails.putIfAbsent(cat, () => {})['diagnosis'] =
                                  val.trim();
                            }),
                            onClear: () {
                              setState(() {
                                _chronicError = null;
                                _chronicConditionDetails[cat]?.remove('diagnosis');
                              });
                              _clearVaultNestedMapField(
                                vault,
                                'chronic_condition_details',
                                cat,
                                'diagnosis',
                              );
                            },
                          ),
                          const SizedBox(height: 12),
                          AnamnesisObsidianInputWell(
                            controller: whenCtrl,
                            caption: 'WHEN WAS IT DIAGNOSED? (OPTIONAL)',
                            hintText: 'e.g. In 2021 or approximately 5 years ago',
                            showClearAction: true,
                            onChanged: (val) {
                              final trimmed = val.trim();
                              final map = _chronicConditionDetails.putIfAbsent(cat, () => {});
                              if (trimmed.isNotEmpty) {
                                map['diagnosed_when'] = trimmed;
                              } else {
                                map.remove('diagnosed_when');
                              }
                            },
                            onClear: () {
                              setState(() {
                                _chronicConditionDetails[cat]?.remove('diagnosed_when');
                              });
                              _clearVaultNestedMapField(
                                vault,
                                'chronic_condition_details',
                                cat,
                                'diagnosed_when',
                              );
                            },
                          ),
                          if (cat == 'Cancer or oncological history') ...[
                            const SizedBox(height: 14),
                            const Text(
                              'Oncological stage / clinical status:',
                              style: TextStyle(
                                color: AegisAnamnesisTokens.textSecondary,
                                fontSize: 13,
                                fontWeight: FontWeight.w600,
                              ),
                            ),
                            const SizedBox(height: 8),
                            Wrap(
                              spacing: 8,
                              runSpacing: 8,
                              children: oncoStatusOptions.map((st) {
                                return AnamnesisObsidianChip(
                                  label: st,
                                  isSelected: detail['onco_status'] == st,
                                  onTap: () => setState(() {
                                    _chronicError = null;
                                    _chronicConditionDetails
                                        .putIfAbsent(cat, () => {})['onco_status'] = st;
                                  }),
                                );
                              }).toList(),
                            ),
                          ],
                          const SizedBox(height: 14),
                          const Text(
                            'What is its current status?',
                            style: TextStyle(
                              color: AegisAnamnesisTokens.textSecondary,
                              fontSize: 13,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                          const SizedBox(height: 8),
                          Wrap(
                            spacing: 8,
                            runSpacing: 8,
                            children: statusOptions.map((st) {
                              return AnamnesisObsidianChip(
                                label: st,
                                isSelected: detail['current_status'] == st,
                                onTap: () => setState(() {
                                  _chronicError = null;
                                  _chronicConditionDetails
                                      .putIfAbsent(cat, () => {})['current_status'] = st;
                                }),
                              );
                            }).toList(),
                          ),
                          const SizedBox(height: 14),
                          const Text(
                            'Does this condition currently bother you?',
                            style: TextStyle(
                              color: AegisAnamnesisTokens.textSecondary,
                              fontSize: 13,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                          const SizedBox(height: 8),
                          Wrap(
                            spacing: 8,
                            runSpacing: 8,
                            children: bothersOptions.map((bOpt) {
                              return AnamnesisObsidianChip(
                                label: bOpt,
                                isSelected: detail['currently_bothers'] == bOpt,
                                onTap: () => setState(() {
                                  _chronicError = null;
                                  final map =
                                      _chronicConditionDetails.putIfAbsent(cat, () => {});
                                  map['currently_bothers'] = bOpt;
                                  if (bOpt == "No, it doesn't currently bother me" ||
                                      bOpt == 'Not sure') {
                                    symCtrl.clear();
                                    map.remove('current_symptoms_text');
                                  }
                                }),
                              );
                            }).toList(),
                          ),
                          if (showSymptomField) ...[
                            const SizedBox(height: 12),
                            AnamnesisObsidianInputWell(
                              controller: symCtrl,
                              caption: 'WHAT SYMPTOMS ARE YOU EXPERIENCING? (OPTIONAL)',
                              hintText: symptomHints[cat] ??
                                  'e.g. Describe any current symptoms you notice',
                              showClearAction: true,
                              onChanged: (val) {
                                final trimmed = val.trim();
                                final map =
                                    _chronicConditionDetails.putIfAbsent(cat, () => {});
                                if (trimmed.isNotEmpty) {
                                  map['current_symptoms_text'] = trimmed;
                                } else {
                                  map.remove('current_symptoms_text');
                                }
                              },
                              onClear: () {
                                setState(() {
                                  _chronicConditionDetails[cat]
                                      ?.remove('current_symptoms_text');
                                });
                                _clearVaultNestedMapField(
                                  vault,
                                  'chronic_condition_details',
                                  cat,
                                  'current_symptoms_text',
                                );
                              },
                            ),
                          ],
                          const SizedBox(height: 14),
                          AnamnesisObsidianSaveClearRow(
                            saveLabel: 'Save and collapse',
                            canSave: isCategoryComplete(cat),
                            showClear: false,
                            onSave: () {
                              final map =
                                  _chronicConditionDetails.putIfAbsent(cat, () => {});
                              map['diagnosis'] = diagCtrl.text.trim();
                              final whenText = whenCtrl.text.trim();
                              if (whenText.isNotEmpty) {
                                map['diagnosed_when'] = whenText;
                              } else {
                                map.remove('diagnosed_when');
                              }
                              final bothers = map['currently_bothers'];
                              if (bothers == 'Yes, I occasionally experience symptoms' ||
                                  bothers == 'Yes, I frequently experience symptoms') {
                                final symText = symCtrl.text.trim();
                                if (symText.isNotEmpty) {
                                  map['current_symptoms_text'] = symText;
                                } else {
                                  map.remove('current_symptoms_text');
                                }
                              } else {
                                symCtrl.clear();
                                map.remove('current_symptoms_text');
                              }
                              FocusScope.of(context).unfocus();
                              _clearError();
                              setState(() {
                                _chronicError = null;
                                _activeChronicCategory = null;
                              });
                              _anchorCollapsedCardPostFrame(itemKey);
                            },
                          ),
                        ],
                      ),
                    );
                  },
                ),
            ],
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          title: 'Additional medical history (optional)',
          child: AnamnesisObsidianInputWell(
            controller: _chronicNotesController,
            hintText:
                'e.g. I have a diagnosed lower back disc problem. Symptoms occasionally return after prolonged sitting.',
            showClearAction: true,
            onClear: () => setState(() {
              _clearVaultTextKeysIfPresent(
                vault,
                ['user_text_chronic_diseases', 'text_chronic_diseases'],
              );
            }),
          ),
        ),
      ],
    );
  }

  Widget _stepRecentEvents() {
    final vault = context.read<VaultService>();

    const recentEventOptions = [
      'Cold, flu, COVID-19 or another respiratory viral infection',
      'Food poisoning or gastrointestinal infection',
      'Another infection',
      'Injury or significant physical trauma',
      'Surgery or medical procedure',
      'Hospitalization or emergency visit',
      'Other significant health event',
      'None of the above',
    ];

    const timeframeOptions = <MapEntry<String, String>>[
      MapEntry('Within the last 7 days', '0_7_days'),
      MapEntry('Within the last month', '8_30_days'),
      MapEntry('1–3 months ago', '31_90_days'),
    ];

    const recoveryOptions = [
      'Fully recovered',
      'Improving',
      'Symptoms are still present',
    ];

    bool isEventComplete(String ev) {
      final d = _recentEventDetails[ev];
      if (d == null) return false;
      final tf = (d['timeframe_code'] ?? '').trim();
      final rec = (d['recovery_status'] ?? '').trim();
      return tf.isNotEmpty && rec.isNotEmpty;
    }

    return AnamnesisObsidianStepContainer(
      key: const Key('recent_step_container'),
      title: 'Recent Illnesses & Health Events',
      subtitle:
          'Have you experienced any of the following during the last 3 months?',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('recent_next_button'),
        label: 'NEXT',
        onPressed: () {
          FocusScope.of(context).unfocus();
          if (_recentEvents.isEmpty) {
            _triggerStage4InlineError(
              targetKey: _recentKey,
              applyError: () => _recentError =
                  'Please select your recent events or «None of the above»',
            );
            return;
          }

          if (_recentEvents.contains('None of the above')) {
            _clearError();
            setState(_clearStage4InlineErrors);
            vault.saveAnamnesis('recent_events', ['None of the above']);
            vault.removeAnamnesisKeys(['recent_event_details']);
            vault.saveAnamnesis('recent_illness', 'Healthy (None of the above)');
          } else {
            for (final ev in _recentEvents) {
              if (!isEventComplete(ev)) {
                _triggerStage4InlineError(
                  targetKey: _recentKey,
                  applyError: () {
                    _activeRecentEvent = ev;
                    _recentError =
                        'Please complete timeframe and recovery status for «$ev»';
                  },
                );
                return;
              }
            }

            final cleanDetails = <String, Map<String, String>>{};
            final summaryParts = <String>[];
            for (final ev in _recentEvents) {
              final src = _recentEventDetails[ev]!;
              final cleaned = Map<String, String>.from(src);
              final detText =
                  _recentDetailsControllers[ev]?.text.trim() ?? (cleaned['details'] ?? '').trim();
              if (detText.isNotEmpty) {
                cleaned['details'] = detText;
              } else {
                cleaned.remove('details');
              }
              cleanDetails[ev] = cleaned;
              summaryParts.add("$ev (${cleaned['timeframe']}, ${cleaned['recovery_status']})");
            }

            _clearError();
            setState(_clearStage4InlineErrors);
            vault.saveAnamnesis('recent_events', _recentEvents.toList());
            vault.saveAnamnesis('recent_event_details', cleanDetails);
            vault.saveAnamnesis(
              'recent_illness',
              _clampSummary(summaryParts.join(', '), maxLen: 512),
            );
          }

          final notes = _recentNotesController.text.trim();
          if (notes.isNotEmpty) {
            vault.saveAnamnesis('user_text_recent_illness', notes, userText: notes);
            vault.saveAnamnesis('text_recent_illness', notes);
          } else {
            vault.removeAnamnesisKeys(['user_text_recent_illness', 'text_recent_illness']);
          }

          _nextPage();
        },
      ),
      children: [
        AnamnesisSectionCard(
          key: _recentKey,
          hasError: _recentError != null,
          errorText: _recentError,
          errorBadgeKey: const Key('recent_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: recentEventOptions.map((ev) {
              if (ev == 'None of the above') {
                final isNoneSel = _recentEvents.contains('None of the above');
                return AnamnesisObsidianOptionCard(
                  label: ev,
                  isSelected: isNoneSel,
                  onTap: () {
                    _clearError();
                    setState(() {
                      _recentError = null;
                      for (final existing in _recentEvents.toList()) {
                        _recentDetailsControllers[existing]?.clear();
                      }
                      _recentEvents.clear();
                      _recentEventDetails.clear();
                      _activeRecentEvent = null;
                      if (!isNoneSel) {
                        _recentEvents.add('None of the above');
                      }
                    });
                  },
                );
              }

              final isSel = _recentEvents.contains(ev);
              final isActive = _activeRecentEvent == ev;
              final isComplete = isEventComplete(ev);
              final detail = _recentEventDetails[ev] ?? {};
              final chosenTfLabel = detail['timeframe'] ?? '';
              final chosenRecovery = detail['recovery_status'] ?? '';
              final detailsCtrl = _getMapController(_recentDetailsControllers, ev);
              final itemKey = _recentEventItemKeys.putIfAbsent(
                ev,
                () => GlobalKey(),
              );

              return AnamnesisObsidianMatryoshkaCard(
                key: itemKey,
                checkboxKey: ValueKey('recent_checkbox_$ev'),
                label: ev,
                isSelected: isSel,
                isExpanded: isActive,
                collapsedSummary: isComplete
                    ? '$chosenTfLabel • $chosenRecovery'
                    : 'Incomplete details: tap to complete',
                isSummaryIncomplete: !isComplete,
                editLabel: 'Edit',
                expandedHeaderTag: 'EVENT DETAILS',
                onToggleCheckbox: () {
                  _clearError();
                  setState(() {
                    _recentError = null;
                    _recentEvents.remove('None of the above');
                    if (isSel) {
                      _recentEvents.remove(ev);
                      _recentEventDetails.remove(ev);
                      _recentDetailsControllers[ev]?.clear();
                      if (_activeRecentEvent == ev) {
                        _activeRecentEvent = null;
                      }
                    } else {
                      _recentEvents.add(ev);
                      _recentEventDetails[ev] ??= {};
                      _activeRecentEvent = ev;
                    }
                  });
                },
                onTapTitle: () {
                  _clearError();
                  final bool collapsingCurrent = isSel && isActive;
                  setState(() {
                    _recentError = null;
                    _recentEvents.remove('None of the above');
                    if (!isSel) {
                      _recentEvents.add(ev);
                      _recentEventDetails[ev] ??= {};
                      _activeRecentEvent = ev;
                    } else {
                      _activeRecentEvent = isActive ? null : ev;
                    }
                  });
                  if (collapsingCurrent) {
                    _anchorCollapsedCardPostFrame(itemKey);
                  }
                },
                expandedChild: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Text(
                      'Details for: $ev',
                      style: const TextStyle(
                        color: AegisAnamnesisTokens.stepHeaderCyan,
                        fontWeight: FontWeight.w700,
                        fontSize: 13.5,
                      ),
                    ),
                    const SizedBox(height: 10),
                    const Text(
                      'When did this happen?',
                      style: TextStyle(
                        color: AegisAnamnesisTokens.textSecondary,
                        fontSize: 13,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                    const SizedBox(height: 8),
                    Wrap(
                      spacing: 8,
                      runSpacing: 8,
                      children: timeframeOptions.map((entry) {
                        return AnamnesisObsidianChip(
                          label: entry.key,
                          isSelected: detail['timeframe_code'] == entry.value,
                          onTap: () => setState(() {
                            _recentError = null;
                            final map = _recentEventDetails.putIfAbsent(ev, () => {});
                            map['timeframe'] = entry.key;
                            map['timeframe_code'] = entry.value;
                          }),
                        );
                      }).toList(),
                    ),
                    const SizedBox(height: 14),
                    const Text(
                      'How are you feeling now?',
                      style: TextStyle(
                        color: AegisAnamnesisTokens.textSecondary,
                        fontSize: 13,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                    const SizedBox(height: 8),
                    Wrap(
                      spacing: 8,
                      runSpacing: 8,
                      children: recoveryOptions.map((rec) {
                        return AnamnesisObsidianChip(
                          label: rec,
                          isSelected: detail['recovery_status'] == rec,
                          onTap: () => setState(() {
                            _recentError = null;
                            _recentEventDetails
                                .putIfAbsent(ev, () => {})['recovery_status'] = rec;
                          }),
                        );
                      }).toList(),
                    ),
                    const SizedBox(height: 12),
                    AnamnesisObsidianInputWell(
                      controller: detailsCtrl,
                      caption: 'ADDITIONAL DETAILS (OPTIONAL)',
                      hintText: 'e.g. Fever for 3 days, treated at home',
                      showClearAction: true,
                      onChanged: (val) {
                        final trimmed = val.trim();
                        final map = _recentEventDetails.putIfAbsent(ev, () => {});
                        if (trimmed.isNotEmpty) {
                          map['details'] = trimmed;
                        } else {
                          map.remove('details');
                        }
                      },
                      onClear: () {
                        setState(() {
                          _recentEventDetails[ev]?.remove('details');
                        });
                        _clearVaultNestedMapField(
                          vault,
                          'recent_event_details',
                          ev,
                          'details',
                        );
                      },
                    ),
                    const SizedBox(height: 14),
                    AnamnesisObsidianSaveClearRow(
                      saveLabel: 'Save and collapse',
                      canSave: isEventComplete(ev),
                      showClear: false,
                      onSave: () {
                        final map = _recentEventDetails.putIfAbsent(ev, () => {});
                        final detText = detailsCtrl.text.trim();
                        if (detText.isNotEmpty) {
                          map['details'] = detText;
                        } else {
                          map.remove('details');
                        }
                        FocusScope.of(context).unfocus();
                        _clearError();
                        setState(() {
                          _recentError = null;
                          _activeRecentEvent = null;
                        });
                        _anchorCollapsedCardPostFrame(itemKey);
                      },
                    ),
                  ],
                ),
              );
            }).toList(),
          ),
        ),
        const SizedBox(height: 16),
        AnamnesisSectionCard(
          title: 'Anything else you would like to mention? (optional)',
          child: AnamnesisObsidianInputWell(
            controller: _recentNotesController,
            hintText:
                'e.g. I had a bad flu about 6 weeks ago and still feel more tired than usual.',
            showClearAction: true,
            onClear: () => setState(() {
              _clearVaultTextKeysIfPresent(
                vault,
                ['user_text_recent_illness', 'text_recent_illness'],
              );
            }),
          ),
        ),
      ],
    );
  }

  Widget _stepSafeSpace() {
    final vault = context.read<VaultService>();

    const statusOptions = [
      'I have been diagnosed with one or more of these infections',
      'I have not been diagnosed with any of these infections',
      'I have had negative test results',
      "I don't know / I haven't been tested",
      'Prefer not to answer',
    ];

    const infectionList = [
      'Hepatitis B',
      'Hepatitis C',
      'HIV',
      'Tuberculosis',
      'Syphilis',
    ];

    const diagnosedKey =
        'I have been diagnosed with one or more of these infections';
    const negativeKey = 'I have had negative test results';

    return AnamnesisObsidianStepContainer(
      key: const Key('infectious_step_container'),
      title: 'Infectious Disease History',
      subtitle: 'Confidential clinical context regarding infectious screening.',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('infectious_next_button'),
        label: 'NEXT',
        onPressed: () {
          FocusScope.of(context).unfocus();
          if (_infectiousHistoryStatus == null) {
            _triggerStage4InlineError(
              targetKey: _infectiousStatusKey,
              applyError: () =>
                  _infectiousStatusError = 'Please select one of the options above',
            );
            return;
          }

          if (_infectiousHistoryStatus == diagnosedKey &&
              _infectiousDiagnosed.isEmpty) {
            _triggerStage4InlineError(
              targetKey: _infectiousDiagnosedKey,
              applyError: () => _infectiousDiagnosedError =
                  'Please select at least one diagnosed infection',
            );
            return;
          }

          _clearError();
          setState(_clearStage4InlineErrors);
          vault.saveAnamnesis(
            'infectious_history_status',
            _infectiousHistoryStatus,
          );

          if (_infectiousHistoryStatus == diagnosedKey) {
            vault.saveAnamnesis(
              'infectious_diagnosed',
              _infectiousDiagnosed.toList(),
            );
            vault.removeAnamnesisKeys([
              'infectious_tested_negative',
              'infectious_last_tested',
            ]);

            final legacySummary = _infectiousDiagnosed
                .map((inf) => inf == 'Tuberculosis' ? 'Tuberculosis (TBC)' : inf)
                .join(', ');
            vault.saveAnamnesis('critical_infections', legacySummary);

            final notes = _infectiousDiagnosedNotesController.text.trim();
            if (notes.isNotEmpty) {
              vault.saveAnamnesis(
                'user_text_critical_infections',
                notes,
                userText: notes,
              );
              vault.saveAnamnesis('text_critical_infections', notes);
            } else {
              vault.removeAnamnesisKeys([
                'user_text_critical_infections',
                'text_critical_infections',
              ]);
            }
          } else if (_infectiousHistoryStatus == negativeKey) {
            vault.removeAnamnesisKeys([
              'infectious_diagnosed',
              'user_text_critical_infections',
              'text_critical_infections',
            ]);

            if (_infectiousTestedNegative.isNotEmpty) {
              vault.saveAnamnesis(
                'infectious_tested_negative',
                _infectiousTestedNegative.toList(),
              );
            } else {
              vault.removeAnamnesisKeys(['infectious_tested_negative']);
            }

            final lastTested = _infectiousLastTestedController.text.trim();
            if (lastTested.isNotEmpty) {
              vault.saveAnamnesis('infectious_last_tested', lastTested);
            } else {
              vault.removeAnamnesisKeys(['infectious_last_tested']);
            }

            vault.saveAnamnesis(
              'critical_infections',
              'Negative test results reported',
            );
          } else {
            vault.removeAnamnesisKeys([
              'infectious_diagnosed',
              'infectious_tested_negative',
              'infectious_last_tested',
              'user_text_critical_infections',
              'text_critical_infections',
            ]);

            if (_infectiousHistoryStatus == 'Prefer not to answer') {
              vault.saveAnamnesis(
                'critical_infections',
                'User declined to answer',
              );
            } else if (_infectiousHistoryStatus ==
                "I don't know / I haven't been tested") {
              vault.saveAnamnesis('critical_infections', 'Unknown / Not tested');
            } else {
              vault.saveAnamnesis(
                'critical_infections',
                'No diagnosed chronic infections',
              );
            }
          }

          _nextPage();
        },
      ),
      children: [
        Container(
          margin: const EdgeInsets.only(bottom: 16),
          padding: const EdgeInsets.all(14),
          decoration: BoxDecoration(
            borderRadius: BorderRadius.circular(14),
            gradient: const LinearGradient(
              begin: Alignment.topLeft,
              end: Alignment.bottomRight,
              colors: [
                AegisAnamnesisTokens.glassSelectedStart,
                AegisAnamnesisTokens.glassSelectedEnd,
              ],
            ),
            border: Border.all(
              color: AegisAnamnesisTokens.bioCyan.withValues(alpha: 0.35),
            ),
          ),
          child: const Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Padding(
                padding: EdgeInsets.only(top: 2),
                child: Icon(
                  Icons.shield_outlined,
                  size: 18,
                  color: AegisAnamnesisTokens.stepHeaderCyan,
                ),
              ),
              SizedBox(width: 10),
              Expanded(
                child: Text(
                  'Your health information is personal and treated with care. These questions help us understand your medical history. You can choose not to answer.',
                  style: TextStyle(
                    color: AegisAnamnesisTokens.textSecondary,
                    fontSize: 13.5,
                    height: 1.4,
                  ),
                ),
              ),
            ],
          ),
        ),
        AnamnesisSectionCard(
          key: _infectiousStatusKey,
          title: 'Which statement best describes your history?',
          hasError: _infectiousStatusError != null,
          errorText: _infectiousStatusError,
          errorBadgeKey: const Key('infectious_status_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < statusOptions.length; i++) ...[
                AnamnesisObsidianOptionCard(
                  label: statusOptions[i],
                  isSelected: _infectiousHistoryStatus == statusOptions[i],
                  onTap: () {
                    final st = statusOptions[i];
                    _clearError();
                    setState(() {
                      _infectiousStatusError = null;
                      _infectiousDiagnosedError = null;
                      _infectiousHistoryStatus = st;
                      if (st != diagnosedKey) {
                        _infectiousDiagnosed.clear();
                        _infectiousDiagnosedNotesController.clear();
                      }
                      if (st != negativeKey) {
                        _infectiousTestedNegative.clear();
                        _infectiousLastTestedController.clear();
                      }
                    });
                  },
                ),
                if (i < statusOptions.length - 1) const SizedBox(height: 10),
              ],
            ],
          ),
        ),
        if (_infectiousHistoryStatus == diagnosedKey) ...[
          const SizedBox(height: 12),
          AnamnesisInlineValidationBox(
            key: _infectiousDiagnosedKey,
            hasError: _infectiousDiagnosedError != null,
            errorText: _infectiousDiagnosedError,
            errorBadgeKey: const Key('infectious_diagnosed_error_badge'),
            padding: EdgeInsets.zero,
            child: AnamnesisArgonSubpanel(
              headerTag: 'DIAGNOSED INFECTIONS',
              showConnectorStem: true,
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  const Text(
                    'Which infections were diagnosed?',
                    style: TextStyle(
                      color: AegisAnamnesisTokens.textPrimary,
                      fontWeight: FontWeight.w600,
                      fontSize: 14,
                    ),
                  ),
                  const SizedBox(height: 10),
                  for (int i = 0; i < infectionList.length; i++) ...[
                    AnamnesisObsidianOptionCard(
                      label: infectionList[i],
                      isSelected:
                          _infectiousDiagnosed.contains(infectionList[i]),
                      onTap: () {
                        final inf = infectionList[i];
                        final isInfSel = _infectiousDiagnosed.contains(inf);
                        _clearError();
                        setState(() {
                          _infectiousDiagnosedError = null;
                          if (isInfSel) {
                            _infectiousDiagnosed.remove(inf);
                          } else {
                            _infectiousDiagnosed.add(inf);
                          }
                        });
                      },
                    ),
                    if (i < infectionList.length - 1) const SizedBox(height: 8),
                  ],
                  const SizedBox(height: 12),
                  AnamnesisObsidianInputWell(
                    controller: _infectiousDiagnosedNotesController,
                    caption: 'CURRENT STATUS OR ADDITIONAL DETAILS (OPTIONAL)',
                    hintText:
                        'e.g. Hepatitis B was diagnosed several years ago, and I currently receive medical follow-up.',
                    showClearAction: true,
                    onClear: () => setState(() {
                      _clearVaultTextKeysIfPresent(
                        vault,
                        ['user_text_critical_infections', 'text_critical_infections'],
                      );
                    }),
                  ),
                ],
              ),
            ),
          ),
        ],
        if (_infectiousHistoryStatus == negativeKey) ...[
          const SizedBox(height: 12),
          AnamnesisArgonSubpanel(
            headerTag: 'TEST HISTORY (OPTIONAL)',
            showConnectorStem: true,
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                const Text(
                  'Which infections were you tested for? (optional)',
                  style: TextStyle(
                    color: AegisAnamnesisTokens.textPrimary,
                    fontWeight: FontWeight.w600,
                    fontSize: 14,
                  ),
                ),
                const SizedBox(height: 10),
                for (int i = 0; i < infectionList.length; i++) ...[
                  AnamnesisObsidianOptionCard(
                    label: infectionList[i],
                    isSelected:
                        _infectiousTestedNegative.contains(infectionList[i]),
                    onTap: () {
                      final inf = infectionList[i];
                      final isInfSel = _infectiousTestedNegative.contains(inf);
                      _clearError();
                      setState(() {
                        if (isInfSel) {
                          _infectiousTestedNegative.remove(inf);
                        } else {
                          _infectiousTestedNegative.add(inf);
                        }
                      });
                    },
                  ),
                  if (i < infectionList.length - 1) const SizedBox(height: 8),
                ],
                const SizedBox(height: 12),
                AnamnesisObsidianInputWell(
                  controller: _infectiousLastTestedController,
                  caption: 'WHEN WERE YOU LAST TESTED? (OPTIONAL)',
                  hintText: 'e.g. About 6 months ago',
                  showClearAction: true,
                  onClear: () => setState(() {
                    _clearVaultTextKeysIfPresent(vault, ['infectious_last_tested']);
                  }),
                ),
              ],
            ),
          ),
        ],
      ],
    );
  }

  Widget _stepHeredity() {
    final vault = context.read<VaultService>();

    const statusOptions = [
      'Yes',
      'No, as far as I know',
      "I don't know my family history",
      'Prefer not to answer',
    ];

    const relativeOptions = [
      'Mother',
      'Father',
      'Brother',
      'Sister',
      'Maternal grandmother',
      'Maternal grandfather',
      'Paternal grandmother',
      'Paternal grandfather',
      'Children',
      'Other blood relatives',
    ];

    const conditionOptions = [
      'Heart and vascular conditions',
      'Stroke',
      'Diabetes mellitus',
      'Oncological / cancer conditions',
      'Neurological conditions',
      'Mental health conditions',
      'Genetic / hereditary conditions',
      'Kidney conditions',
      'Blood clotting disorders',
      'Other conditions',
    ];

    bool isRelativeComplete(String rel) {
      final conds = _familyRelativeConditions[rel];
      if (conds == null || conds.isEmpty) return false;
      if (rel == 'Other blood relatives' &&
          _familyOtherRelController.text.trim().isEmpty) {
        return false;
      }
      return true;
    }

    String buildRelativeSummary(String rel) {
      final conds = conditionOptions
          .where((c) => _familyRelativeConditions[rel]?.contains(c) ?? false)
          .toList();
      final condText = conds.join(', ');
      final extra = _getMapController(_familyDetailsControllers, rel).text.trim();
      final relSpec =
          rel == 'Other blood relatives' ? _familyOtherRelController.text.trim() : '';
      final prefix = relSpec.isNotEmpty ? '$relSpec: ' : '';
      if (extra.isNotEmpty) {
        return '$prefix$condText • $extra';
      }
      return '$prefix$condText';
    }

    return AnamnesisObsidianStepContainer(
      key: const Key('family_step_container'),
      title: 'Family Archive',
      subtitle:
          'Do any of your blood relatives have medical conditions you know about?',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('family_next_button'),
        label: 'NEXT',
        onPressed: () {
          FocusScope.of(context).unfocus();
          if (_familyHistoryStatus == null) {
            _triggerStage4InlineError(
              targetKey: _familyStatusKey,
              applyError: () =>
                  _familyStatusError = 'Please select one of the options above',
            );
            return;
          }

          if (_familyHistoryStatus == 'Yes') {
            if (_familyRelatives.isEmpty) {
              _triggerStage4InlineError(
                targetKey: _familyRelativesKey,
                applyError: () => _familyRelativesError =
                    'Please select at least one blood relative or change your answer above',
              );
              return;
            }

            final orderedRelatives = relativeOptions
                .where((r) => _familyRelatives.contains(r))
                .toList();
            final detailsPayload = <String, Map<String, dynamic>>{};
            final summaryParts = <String>[];

            for (final rel in orderedRelatives) {
              if (rel == 'Other blood relatives' &&
                  _familyOtherRelController.text.trim().isEmpty) {
                _triggerStage4InlineError(
                  targetKey: _familyRelativesKey,
                  applyError: () {
                    _activeFamilyRelative = rel;
                    _familyRelativesError =
                        'Please specify the relationship for «Other blood relatives»';
                  },
                );
                return;
              }
              final chosen = _familyRelativeConditions[rel] ?? <String>{};
              final orderedConds =
                  conditionOptions.where((c) => chosen.contains(c)).toList();
              if (orderedConds.isEmpty) {
                _triggerStage4InlineError(
                  targetKey: _familyRelativesKey,
                  applyError: () {
                    _activeFamilyRelative = rel;
                    _familyRelativesError =
                        'Please select at least one condition for «$rel»';
                  },
                );
                return;
              }

              final relMap = <String, dynamic>{
                'conditions': orderedConds,
              };
              if (rel == 'Other blood relatives') {
                relMap['relationship_detail'] =
                    _familyOtherRelController.text.trim();
              }
              final notesText =
                  _getMapController(_familyDetailsControllers, rel).text.trim();
              if (notesText.isNotEmpty) {
                relMap['details'] = notesText;
              }
              detailsPayload[rel] = relMap;

              final relLabel = (rel == 'Other blood relatives' &&
                      relMap['relationship_detail'] != null)
                  ? "$rel (${relMap['relationship_detail']})"
                  : rel;
              summaryParts.add("$relLabel: ${orderedConds.join(', ')}");
            }

            _clearError();
            setState(_clearStage4InlineErrors);
            vault.saveAnamnesis('family_history_status', 'Yes');
            vault.saveAnamnesis('family_history_relatives', orderedRelatives);
            vault.saveAnamnesis('family_history_details', detailsPayload);
            vault.saveAnamnesis(
              'heredity_risks',
              _clampSummary(summaryParts.join('; ')),
            );
            vault.removeAnamnesisKeys([
              'user_text_heredity_risks',
              'text_heredity_risks',
            ]);
          } else {
            _clearError();
            setState(_clearStage4InlineErrors);
            vault.saveAnamnesis('family_history_status', _familyHistoryStatus);
            vault.saveAnamnesis('heredity_risks', _familyHistoryStatus!);
            vault.removeAnamnesisKeys([
              'family_history_relatives',
              'family_history_details',
              'user_text_heredity_risks',
              'text_heredity_risks',
            ]);
          }

          _nextPage();
        },
      ),
      children: [
        AnamnesisSectionCard(
          key: _familyStatusKey,
          hasError: _familyStatusError != null,
          errorText: _familyStatusError,
          errorBadgeKey: const Key('family_status_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < statusOptions.length; i++) ...[
                AnamnesisObsidianOptionCard(
                  label: statusOptions[i],
                  isSelected: _familyHistoryStatus == statusOptions[i],
                  onTap: () {
                    final st = statusOptions[i];
                    _clearError();
                    setState(() {
                      _familyStatusError = null;
                      _familyRelativesError = null;
                      _familyHistoryStatus = st;
                      if (st != 'Yes') {
                        _activeFamilyRelative = null;
                      }
                    });
                  },
                ),
                if (i < statusOptions.length - 1) const SizedBox(height: 10),
              ],
            ],
          ),
        ),
        if (_familyHistoryStatus == 'Yes') ...[
          const SizedBox(height: 16),
          AnamnesisSectionCard(
            key: _familyRelativesKey,
            title: 'Select affected blood relatives and add known conditions:',
            hasError: _familyRelativesError != null,
            errorText: _familyRelativesError,
            errorBadgeKey: const Key('family_relatives_error_badge'),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: relativeOptions.map((rel) {
                final isSel = _familyRelatives.contains(rel);
                final isActive = _activeFamilyRelative == rel;
                final isComplete = isRelativeComplete(rel);
                final detailsCtrl =
                    _getMapController(_familyDetailsControllers, rel);
                final chosenConds =
                    _familyRelativeConditions[rel] ?? <String>{};
                final itemKey = _familyRelativeItemKeys.putIfAbsent(
                  rel,
                  () => GlobalKey(),
                );

                return AnamnesisObsidianMatryoshkaCard(
                  key: itemKey,
                  checkboxKey: ValueKey('fh_checkbox_$rel'),
                  label: rel,
                  isSelected: isSel,
                  isExpanded: isActive,
                  collapsedSummary: isComplete
                      ? buildRelativeSummary(rel)
                      : 'Incomplete details: tap to complete',
                  isSummaryIncomplete: !isComplete,
                  editLabel: 'Edit',
                  expandedHeaderTag: 'RELATIVE HISTORY',
                  onToggleCheckbox: () {
                    _clearError();
                    setState(() {
                      _familyRelativesError = null;
                      if (isSel) {
                        _familyRelatives.remove(rel);
                        _familyRelativeConditions.remove(rel);
                        detailsCtrl.clear();
                        if (rel == 'Other blood relatives') {
                          _familyOtherRelController.clear();
                        }
                        if (_activeFamilyRelative == rel) {
                          _activeFamilyRelative = null;
                        }
                      } else {
                        _familyRelatives.add(rel);
                        _familyRelativeConditions.putIfAbsent(
                          rel,
                          () => <String>{},
                        );
                        _activeFamilyRelative = rel;
                      }
                    });
                  },
                  onTapTitle: () {
                    _clearError();
                    final bool collapsingCurrent = isSel && isActive;
                    setState(() {
                      _familyRelativesError = null;
                      if (!isSel) {
                        _familyRelatives.add(rel);
                        _familyRelativeConditions.putIfAbsent(
                          rel,
                          () => <String>{},
                        );
                        _activeFamilyRelative = rel;
                      } else {
                        _activeFamilyRelative = isActive ? null : rel;
                      }
                    });
                    if (collapsingCurrent) {
                      _anchorCollapsedCardPostFrame(itemKey);
                    }
                  },
                  expandedChild: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      Text(
                        'Family history for: $rel',
                        style: const TextStyle(
                          color: AegisAnamnesisTokens.stepHeaderCyan,
                          fontWeight: FontWeight.w700,
                          fontSize: 13.5,
                        ),
                      ),
                      if (rel == 'Other blood relatives') ...[
                        const SizedBox(height: 12),
                        AnamnesisObsidianInputWell(
                          controller: _familyOtherRelController,
                          caption: 'SPECIFY RELATIONSHIP',
                          hintText: 'e.g. Aunt, uncle, cousin',
                          showClearAction: true,
                          onChanged: (_) => setState(() {
                            _familyRelativesError = null;
                          }),
                          onClear: () {
                            setState(() {
                              _familyRelativesError = null;
                            });
                            _clearVaultNestedMapField(
                              vault,
                              'family_history_details',
                              'Other blood relatives',
                              'relationship_detail',
                            );
                          },
                        ),
                      ],
                      const SizedBox(height: 12),
                      const Text(
                        'Known medical conditions (select all that apply):',
                        style: TextStyle(
                          color: AegisAnamnesisTokens.textSecondary,
                          fontSize: 13,
                          fontWeight: FontWeight.w600,
                        ),
                      ),
                      const SizedBox(height: 8),
                      Wrap(
                        spacing: 8,
                        runSpacing: 8,
                        children: conditionOptions.map((cond) {
                          final isCSel = chosenConds.contains(cond);
                          return AnamnesisObsidianChip(
                            label: cond,
                            isSelected: isCSel,
                            onTap: () {
                              _clearError();
                              setState(() {
                                _familyRelativesError = null;
                                final setForRel = _familyRelativeConditions
                                    .putIfAbsent(rel, () => <String>{});
                                if (isCSel) {
                                  setForRel.remove(cond);
                                } else {
                                  setForRel.add(cond);
                                }
                              });
                            },
                          );
                        }).toList(),
                      ),
                      const SizedBox(height: 12),
                      AnamnesisObsidianInputWell(
                        controller: detailsCtrl,
                        caption: 'ADDITIONAL DETAILS (OPTIONAL)',
                        hintText:
                            'e.g. Type 2 diabetes, hypertension, colon cancer, other details',
                        maxLines: null,
                        showClearAction: true,
                        onClear: () {
                          setState(() {});
                          _clearVaultNestedMapField(
                            vault,
                            'family_history_details',
                            rel,
                            'details',
                          );
                        },
                      ),
                      const SizedBox(height: 14),
                      AnamnesisObsidianSaveClearRow(
                        saveLabel: 'Save and collapse',
                        canSave: isRelativeComplete(rel),
                        showClear: false,
                        onSave: () {
                          FocusScope.of(context).unfocus();
                          _clearError();
                          setState(() {
                            _familyRelativesError = null;
                            _activeFamilyRelative = null;
                          });
                          _anchorCollapsedCardPostFrame(itemKey);
                        },
                      ),
                    ],
                  ),
                );
              }).toList(),
            ),
          ),
        ],
      ],
    );
  }

  void _archiveMedicationDraft(String cat) {
    final nameText = _getMapController(_medicationNameControllers, cat).text;
    final courseText = _getMapController(_medicationCourseControllers, cat).text;
    if (nameText.trim().isNotEmpty || courseText.trim().isNotEmpty) {
      _medicationDraftArchive[cat] = {
        'names': nameText,
        'course': courseText,
      };
    } else {
      _medicationDraftArchive.remove(cat);
    }
  }

  void _uncheckMedicationCategory(String cat) {
    _archiveMedicationDraft(cat);
    _medicationCategories.remove(cat);
    if (_activeMedicationCategory == cat) {
      _activeMedicationCategory = null;
    }
  }

  void _checkAndOpenMedicationCategory(String cat) {
    final nameCtrl = _getMapController(_medicationNameControllers, cat);
    final courseCtrl = _getMapController(_medicationCourseControllers, cat);
    final archived = _medicationDraftArchive[cat];
    if (archived != null) {
      if (nameCtrl.text.isEmpty && (archived['names'] ?? '').isNotEmpty) {
        nameCtrl.text = archived['names']!;
      }
      if (courseCtrl.text.isEmpty && (archived['course'] ?? '').isNotEmpty) {
        courseCtrl.text = archived['course']!;
      }
    }
    _medicationCategories.add(cat);
    _activeMedicationCategory = cat;
  }

  void _permanentlyClearMedicationCategory(String cat) {
    _medicationDraftArchive.remove(cat);
    _medicationNameControllers[cat]?.clear();
    _medicationCourseControllers[cat]?.clear();
  }

  Widget _stepMeds() {
    final vault = context.read<VaultService>();

    const statusOptions = [
      'Yes',
      'No',
      'Not sure',
      'Prefer not to answer',
    ];

    const categoryOptions = [
      'Prescription medications',
      'Over-the-counter medications',
      'Vitamins',
      'Supplements and herbal products',
    ];

    const nameHints = <String, String>{
      'Prescription medications':
          'e.g. Amoxicillin, tablets; physician-prescribed injections',
      'Over-the-counter medications': 'e.g. Ibuprofen, tablets; nasal spray',
      'Vitamins': 'e.g. Vitamin B6, intramuscular injections; Vitamin D, tablets',
      'Supplements and herbal products':
          'e.g. Ashwagandha, herbal extract; other dietary supplements',
    };

    const courseHints = <String, String>{
      'Prescription medications':
          'e.g. I have been taking a prescribed antibiotic for a week, started November 10',
      'Over-the-counter medications':
          'e.g. I only take a painkiller for headaches',
      'Vitamins': 'e.g. I take a 1-month course followed by a 2-week break',
      'Supplements and herbal products':
          'e.g. I take a 1-month course followed by a 2-week break',
    };

    bool hasArchivedDraft(String cat) {
      final archived = _medicationDraftArchive[cat];
      if (archived != null &&
          ((archived['names'] ?? '').trim().isNotEmpty ||
              (archived['course'] ?? '').trim().isNotEmpty)) {
        return true;
      }
      final nText = _medicationNameControllers[cat]?.text.trim() ?? '';
      final cText = _medicationCourseControllers[cat]?.text.trim() ?? '';
      return nText.isNotEmpty || cText.isNotEmpty;
    }

    String buildCategorySummary(String cat) {
      final names = _getMapController(_medicationNameControllers, cat).text.trim();
      final course = _getMapController(_medicationCourseControllers, cat).text.trim();
      if (course.isNotEmpty) {
        return '$names • $course';
      }
      return names;
    }

    return AnamnesisObsidianStepContainer(
      key: const Key('meds_step_container'),
      title: 'Medications and Supplements',
      subtitle:
          'Do you currently take any medications, vitamins, or supplements?',
      bottomBar: AnamnesisObsidianActionButton(
        buttonKey: const Key('meds_finish_button'),
        label: 'FINISH',
        enabled: !_isSubmitting,
        isLoading: _isSubmitting,
        loadingIndicatorKey: const Key('meds_finish_loading_indicator'),
        onPressed: _isSubmitting
            ? null
            : () async {
          FocusScope.of(context).unfocus();
          if (_isSubmitting || _hasNavigatedAfterSubmit) return;

          if (_medicationsStatus == null) {
            _triggerStage4InlineError(
              targetKey: _medsStatusKey,
              applyError: () =>
                  _medsStatusError = 'Please select one of the options above',
            );
            return;
          }

          if (_medicationsStatus == 'Yes') {
            if (_medicationCategories.isEmpty) {
              _triggerStage4InlineError(
                targetKey: _medsCategoriesKey,
                applyError: () => _medsCategoriesError =
                    'Please select at least one category or change your answer above',
              );
              return;
            }

            final orderedCats = categoryOptions
                .where((c) => _medicationCategories.contains(c))
                .toList();
            final detailsPayload = <String, Map<String, String>>{};
            final summaryParts = <String>[];

            for (final cat in orderedCats) {
              final names =
                  _getMapController(_medicationNameControllers, cat).text.trim();
              if (names.isEmpty) {
                _triggerStage4InlineError(
                  targetKey: _medsCategoriesKey,
                  applyError: () {
                    _activeMedicationCategory = cat;
                    _medsCategoriesError =
                        'Please enter at least one medication or supplement name for «$cat»';
                  },
                );
                return;
              }
              final course =
                  _getMapController(_medicationCourseControllers, cat).text.trim();
              final catMap = <String, String>{'names': names};
              if (course.isNotEmpty) {
                catMap['course'] = course;
              }
              detailsPayload[cat] = catMap;
              summaryParts.add('$cat ($names)');
            }

            vault.saveAnamnesis('medications_status', 'Yes');
            vault.saveAnamnesis('medication_categories', orderedCats);
            vault.saveAnamnesis('medication_details', detailsPayload);
            vault.saveAnamnesis(
              'medications',
              _clampSummary(summaryParts.join('; ')),
            );
            vault.removeAnamnesisKeys([
              'user_text_medications',
              'text_medications',
            ]);
          } else {
            vault.saveAnamnesis('medications_status', _medicationsStatus);
            vault.saveAnamnesis('medications', _medicationsStatus!);
            vault.removeAnamnesisKeys([
              'medication_categories',
              'medication_details',
              'user_text_medications',
              'text_medications',
            ]);
          }

          _clearError(immediate: true);
          setState(() {
            _clearStage4InlineErrors();
            _isSubmitting = true;
          });

          try {
            final auth = Provider.of<AuthSessionManager?>(context, listen: false);
            final apiClient = Provider.of<AegisApiClient?>(context, listen: false);

            await vault.flushPendingWrites();
            if (!mounted) return;

            if (auth == null || !auth.isAuthenticated) {
              _showError(
                'Device pairing required to synchronize anamnesis with Aegis Server.',
              );
              await AegisDevicePairingModal.show(context);
              if (!mounted) return;

              if (auth == null || !auth.isAuthenticated) {
                _showError(
                  'Draft saved securely. Pair device to synchronize with Aegis Server.',
                );
                return;
              }

              await vault.associateGuestDraftToActivePatient();
              if (!mounted) return;

              _showError(
                "Device paired! Tap 'FINISH' to synchronize anamnesis with Aegis Server.",
              );
              return;
            }

            if (apiClient == null) {
              _showError('API client unavailable. Draft saved securely.');
              return;
            }

            final capturedPatientId = vault.activePatientId;
            final capturedEpoch = vault.sessionEpoch;
            setState(() {
              _m1RecoveryNoticeMessage = null;
            });

            final syncResult = await vault.syncAnamnesisToServer(
              apiClient: apiClient,
              authSessionManager: auth,
              shouldContinuePolling: () =>
                  mounted &&
                  !_isScreenDisposed &&
                  vault.activePatientId == capturedPatientId &&
                  vault.sessionEpoch == capturedEpoch,
            );

            if (!mounted ||
                _isScreenDisposed ||
                vault.activePatientId != capturedPatientId ||
                vault.sessionEpoch != capturedEpoch) {
              return;
            }

            if (syncResult.isSuccess) {
              _clearError(immediate: true);
              if (!_hasNavigatedAfterSubmit) {
                _hasNavigatedAfterSubmit = true;
                widget.onM1Completed?.call();
                if (!widget.managedByRootGate && mounted) {
                  Navigator.pushReplacement(
                    context,
                    MaterialPageRoute(
                      builder: (context) => const SmartWatchImportScreen(),
                    ),
                  );
                }
              }
            } else {
              if (syncResult.status == AnamnesisSyncStatus.inFlight) {
                // Non-error informational notice: server continues processing;
                // user may navigate away safely without losing pending operation.
                _clearError(immediate: true);
                setState(() {
                  _m1RecoveryNoticeMessage = syncResult.errorMessage ??
                      'Server is still analyzing your anamnesis. Your submission is saved safely.';
                });
              } else if (syncResult.status == AnamnesisSyncStatus.uncertain) {
                _clearError(immediate: true);
                setState(() {
                  _m1RecoveryNoticeMessage = syncResult.errorMessage ??
                      'Unable to verify server status right now. Your submission key is saved safely.';
                });
              } else if (syncResult.status == AnamnesisSyncStatus.offline) {
                _showError(
                  "Connection timeout or network failure. Draft saved securely. Tap 'FINISH' to retry.",
                );
              } else if (syncResult.status ==
                  AnamnesisSyncStatus.insufficientScopes) {
                _showError(
                  "Access denied: session lacks 'cascade:intake' scope. Please re-pair device.",
                );
              } else if (syncResult.status == AnamnesisSyncStatus.unauthorized) {
                _showError(
                  "Session expired or device not paired. Tap 'FINISH' to re-authenticate.",
                );
              } else {
                _showError(
                  syncResult.errorMessage ??
                      'Synchronization failed. Draft saved securely.',
                );
              }
            }
          } catch (e) {
            if (!mounted) return;
            _showError("Error: $e. Draft saved securely. Tap 'FINISH' to retry.");
          } finally {
            if (mounted) {
              setState(() {
                _isSubmitting = false;
              });
            }
          }
        },
      ),
      children: [
        AnamnesisSectionCard(
          key: _medsStatusKey,
          hasError: _medsStatusError != null,
          errorText: _medsStatusError,
          errorBadgeKey: const Key('meds_status_error_badge'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (int i = 0; i < statusOptions.length; i++) ...[
                AnamnesisObsidianOptionCard(
                  label: statusOptions[i],
                  isSelected: _medicationsStatus == statusOptions[i],
                  onTap: () {
                    final st = statusOptions[i];
                    _clearError();
                    setState(() {
                      _medsStatusError = null;
                      _medsCategoriesError = null;
                      if (_medicationsStatus == 'Yes' && st != 'Yes') {
                        for (final cat in _medicationCategories.toList()) {
                          _archiveMedicationDraft(cat);
                        }
                        _medicationCategories.clear();
                        _activeMedicationCategory = null;
                      }
                      _medicationsStatus = st;
                    });
                  },
                ),
                if (i < statusOptions.length - 1) const SizedBox(height: 10),
              ],
            ],
          ),
        ),
        if (_medicationsStatus == 'Yes') ...[
          const SizedBox(height: 16),
          AnamnesisSectionCard(
            key: _medsCategoriesKey,
            title: 'Select all categories you currently take and fill in details:',
            hasError: _medsCategoriesError != null,
            errorText: _medsCategoriesError,
            errorBadgeKey: const Key('meds_categories_error_badge'),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: categoryOptions.map((cat) {
                final isSel = _medicationCategories.contains(cat);
                final isActive = _activeMedicationCategory == cat;
                final nameCtrl = _getMapController(_medicationNameControllers, cat);
                final courseCtrl =
                    _getMapController(_medicationCourseControllers, cat);
                final hasNames = nameCtrl.text.trim().isNotEmpty;
                final itemKey = _medicationCategoryItemKeys.putIfAbsent(
                  cat,
                  () => GlobalKey(),
                );

                return Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    AnamnesisObsidianMatryoshkaCard(
                      key: itemKey,
                      checkboxKey: ValueKey('med_checkbox_$cat'),
                      label: cat,
                      isSelected: isSel,
                      isExpanded: isActive,
                      collapsedSummary: hasNames
                          ? buildCategorySummary(cat)
                          : 'Incomplete details: tap to enter medication name',
                      isSummaryIncomplete: !hasNames,
                      editLabel: 'Edit',
                      expandedHeaderTag: 'MEDICATION DETAILS',
                      onToggleCheckbox: () {
                        _clearError();
                        setState(() {
                          _medsCategoriesError = null;
                          if (isSel) {
                            _uncheckMedicationCategory(cat);
                          } else {
                            _checkAndOpenMedicationCategory(cat);
                          }
                        });
                      },
                      onTapTitle: () {
                        _clearError();
                        final bool collapsingCurrent = isSel && isActive;
                        setState(() {
                          _medsCategoriesError = null;
                          if (!isSel) {
                            _checkAndOpenMedicationCategory(cat);
                          } else {
                            _activeMedicationCategory = isActive ? null : cat;
                          }
                        });
                        if (collapsingCurrent) {
                          _anchorCollapsedCardPostFrame(itemKey);
                        }
                      },
                      expandedChild: Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          Text(
                            'Details for: $cat',
                            style: const TextStyle(
                              color: AegisAnamnesisTokens.stepHeaderCyan,
                              fontWeight: FontWeight.w700,
                              fontSize: 13.5,
                            ),
                          ),
                          const SizedBox(height: 12),
                          AnamnesisObsidianInputWell(
                            controller: nameCtrl,
                            caption:
                                'MEDICATION OR SUPPLEMENT NAMES & FORM / ROUTE',
                            hintText: nameHints[cat] ?? '',
                            maxLines: null,
                            keyboardType: TextInputType.multiline,
                            showClearAction: true,
                            onChanged: (_) => setState(() {
                              _medsCategoriesError = null;
                              _archiveMedicationDraft(cat);
                            }),
                            onClear: () {
                              setState(() {
                                _medsCategoriesError = null;
                                _archiveMedicationDraft(cat);
                              });
                              _clearVaultNestedMapField(
                                vault,
                                'medication_details',
                                cat,
                                'names',
                              );
                            },
                          ),
                          const Padding(
                            padding: EdgeInsets.only(top: 4),
                            child: Text(
                              'You can list multiple items separated by commas or new lines',
                              style: TextStyle(
                                color: AegisAnamnesisTokens.textMuted,
                                fontSize: 11.5,
                              ),
                            ),
                          ),
                          const SizedBox(height: 12),
                          AnamnesisObsidianInputWell(
                            controller: courseCtrl,
                            caption:
                                'HOW LONG AND HOW HAVE YOU BEEN TAKING THEM? (OPTIONAL)',
                            hintText: courseHints[cat] ?? '',
                            maxLines: null,
                            keyboardType: TextInputType.multiline,
                            showClearAction: true,
                            onChanged: (_) => _archiveMedicationDraft(cat),
                            onClear: () {
                              setState(() {
                                _archiveMedicationDraft(cat);
                              });
                              _clearVaultNestedMapField(
                                vault,
                                'medication_details',
                                cat,
                                'course',
                              );
                            },
                          ),
                          const SizedBox(height: 14),
                          AnamnesisObsidianSaveClearRow(
                            saveLabel: 'Save and collapse',
                            canSave: nameCtrl.text.trim().isNotEmpty,
                            showClear: false,
                            onSave: () {
                              FocusScope.of(context).unfocus();
                              _archiveMedicationDraft(cat);
                              _clearError();
                              setState(() {
                                _medsCategoriesError = null;
                                _activeMedicationCategory = null;
                              });
                              _anchorCollapsedCardPostFrame(itemKey);
                            },
                          ),
                        ],
                      ),
                    ),
                    if (!isSel && hasArchivedDraft(cat))
                      Container(
                        margin: const EdgeInsets.only(bottom: 10),
                        padding: const EdgeInsets.symmetric(
                          horizontal: 12,
                          vertical: 8,
                        ),
                        decoration: BoxDecoration(
                          color: AegisAnamnesisTokens.warningBg,
                          borderRadius: BorderRadius.circular(12),
                          border: Border.all(
                            color: AegisAnamnesisTokens.warningBorder,
                          ),
                        ),
                        child: Row(
                          children: [
                            const Icon(
                              Icons.inventory_2_outlined,
                              size: 15,
                              color: AegisAnamnesisTokens.warningText,
                            ),
                            const SizedBox(width: 8),
                            const Expanded(
                              child: Text(
                                'Draft preserved — re-select category to restore',
                                style: TextStyle(
                                  color: AegisAnamnesisTokens.warningText,
                                  fontSize: 12,
                                ),
                              ),
                            ),
                            AnamnesisClearFlashButton(
                              enabled: true,
                              label: 'Discard draft',
                              onClear: () {
                                _clearError();
                                setState(() {
                                  _permanentlyClearMedicationCategory(cat);
                                });
                              },
                            ),
                          ],
                        ),
                      ),
                  ],
                );
              }).toList(),
            ),
          ),
        ],
      ],
    );
  }

  Widget _stepFinal() => _wrapper(children: [
    _buildTitle("Your Profile is Configured! 🚀"),
    _buildSubtitle("«We've created your digital twin. The neural network now has enough context.»"),

    _buildSelectableOption("Continue ➡️", false, () {
      Navigator.pushReplacement(
          context,
          MaterialPageRoute(builder: (context) => const SmartWatchImportScreen())
      );
    }),
  ]);

  void _nextPage() {
    _cancelPendingScrollCallbacks();
    _clearError(immediate: true);
    setState(() {
      _multiSelect.clear();

      _isSmokingBranch = false;
      _isSmokingFrequencyBranch = false;
      _isAlcoholBranch = false;
      _nicotineSubStep = 0;
      _alcoholSubStep = 0;
      _activeChronicCategory = null;
      _activeRecentEvent = null;
      _activeFamilyRelative = null;
      _activeMedicationCategory = null;
    });

    final int confirmedCard = _currentPage.clamp(0, 16);
    final int nextPageIndex = _currentPage + 1;
    final VaultService vault = context.read<VaultService>();
    if (nextPageIndex >= 1 && nextPageIndex <= 16) {
      vault.saveAnamnesis('anamnesis_last_page', nextPageIndex);
    }
    if (confirmedCard >= 0 && confirmedCard <= 15) {
      AegisApiClient? apiClient;
      AuthSessionManager? auth;
      try {
        apiClient = Provider.of<AegisApiClient>(context, listen: false);
      } catch (_) {}
      try {
        auth = Provider.of<AuthSessionManager>(context, listen: false);
      } catch (_) {}
      unawaited(
        vault.enqueueConfirmedAnamnesisDraftSync(
          completedCard: confirmedCard,
          apiClient: apiClient,
          authSessionManager: auth,
        ),
      );
    }
    _controller.nextPage(
        duration: const Duration(milliseconds: 400),
        curve: Curves.easeInOut
    );
  }
}

void _drawNeonCyanPath(Canvas canvas, Path path, {double strokeWidth = 1.65}) {
  final glowPaint = Paint()
    ..color = const Color(0x4D00E5FF)
    ..style = PaintingStyle.stroke
    ..strokeWidth = strokeWidth + 1.8
    ..strokeCap = StrokeCap.round
    ..strokeJoin = StrokeJoin.round
    ..maskFilter = const MaskFilter.blur(BlurStyle.normal, 2.2);

  final strokePaint = Paint()
    ..color = const Color(0xFF00E5FF)
    ..style = PaintingStyle.stroke
    ..strokeWidth = strokeWidth
    ..strokeCap = StrokeCap.round
    ..strokeJoin = StrokeJoin.round;

  canvas.drawPath(path, glowPaint);
  canvas.drawPath(path, strokePaint);
}

class _AgeShieldIconPainter extends CustomPainter {
  @override
  void paint(Canvas canvas, Size size) {
    final w = size.width;
    final h = size.height;

    final shield = Path()
      ..moveTo(w * 0.50, h * 0.08)
      ..lineTo(w * 0.86, h * 0.20)
      ..lineTo(w * 0.86, h * 0.49)
      ..cubicTo(w * 0.86, h * 0.72, w * 0.67, h * 0.85, w * 0.50, h * 0.92)
      ..cubicTo(w * 0.33, h * 0.85, w * 0.14, h * 0.72, w * 0.14, h * 0.49)
      ..lineTo(w * 0.14, h * 0.20)
      ..close();

    _drawNeonCyanPath(canvas, shield, strokeWidth: 1.7);

    final textPainter = TextPainter(
      text: TextSpan(
        text: '18+',
        style: TextStyle(
          color: const Color(0xFF00E5FF),
          fontSize: w * 0.34,
          fontWeight: FontWeight.w700,
          letterSpacing: -0.4,
          height: 1.0,
        ),
      ),
      textDirection: TextDirection.ltr,
    )..layout();

    textPainter.paint(
      canvas,
      Offset((w - textPainter.width) * 0.5, h * 0.48 - textPainter.height * 0.5),
    );
  }

  @override
  bool shouldRepaint(covariant _AgeShieldIconPainter oldDelegate) => false;
}

class _ClinicalSynthesisIconPainter extends CustomPainter {
  @override
  void paint(Canvas canvas, Size size) {
    final w = size.width;
    final h = size.height;

    // Cross geometry centered upper-left to leave lower-right overlap for heart + ECG
    const double cx = 0.42;
    const double cy = 0.44;
    const double armHalf = 0.125;
    const double armExtent = 0.34;

    final cross = Path()
      ..moveTo(w * (cx - armHalf), h * (cy - armExtent))
      ..lineTo(w * (cx + armHalf), h * (cy - armExtent))
      ..lineTo(w * (cx + armHalf), h * (cy - armHalf))
      ..lineTo(w * (cx + armExtent), h * (cy - armHalf))
      ..lineTo(w * (cx + armExtent), h * (cy + armHalf))
      ..lineTo(w * (cx + armHalf), h * (cy + armHalf))
      ..lineTo(w * (cx + armHalf), h * (cy + armExtent))
      ..lineTo(w * (cx - armHalf), h * (cy + armExtent))
      ..lineTo(w * (cx - armHalf), h * (cy + armHalf))
      ..lineTo(w * (cx - armExtent), h * (cy + armHalf))
      ..lineTo(w * (cx - armExtent), h * (cy - armHalf))
      ..lineTo(w * (cx - armHalf), h * (cy - armHalf))
      ..close();

    _drawNeonCyanPath(canvas, cross, strokeWidth: 1.55);

    // Heart overlapping lower-right of the medical cross
    final hx = w * 0.67;
    final hy = h * 0.65;
    final hw = w * 0.24;
    final hh = h * 0.21;

    final heart = Path()
      ..moveTo(hx, hy - hh * 0.28)
      ..cubicTo(
        hx - hw * 0.32,
        hy - hh * 1.10,
        hx - hw * 1.15,
        hy - hh * 0.72,
        hx - hw * 1.05,
        hy - hh * 0.04,
      )
      ..cubicTo(
        hx - hw * 0.98,
        hy + hh * 0.45,
        hx - hw * 0.38,
        hy + hh * 0.86,
        hx,
        hy + hh * 1.15,
      )
      ..cubicTo(
        hx + hw * 0.38,
        hy + hh * 0.86,
        hx + hw * 0.98,
        hy + hh * 0.45,
        hx + hw * 1.05,
        hy - hh * 0.04,
      )
      ..cubicTo(
        hx + hw * 1.15,
        hy - hh * 0.72,
        hx + hw * 0.32,
        hy - hh * 1.10,
        hx,
        hy - hh * 0.28,
      )
      ..close();

    // Occlude intersecting cross lines cleanly inside the heart
    canvas.drawPath(
      heart,
      Paint()
        ..color = const Color(0xFF061218)
        ..style = PaintingStyle.fill,
    );
    _drawNeonCyanPath(canvas, heart, strokeWidth: 1.45);

    final ecg = Path()
      ..moveTo(hx - hw * 0.78, hy + hh * 0.08)
      ..lineTo(hx - hw * 0.36, hy + hh * 0.08)
      ..lineTo(hx - hw * 0.14, hy - hh * 0.34)
      ..lineTo(hx + hw * 0.12, hy + hh * 0.44)
      ..lineTo(hx + hw * 0.34, hy - hh * 0.04)
      ..lineTo(hx + hw * 0.78, hy + hh * 0.08);

    _drawNeonCyanPath(canvas, ecg, strokeWidth: 1.35);
  }

  @override
  bool shouldRepaint(covariant _ClinicalSynthesisIconPainter oldDelegate) =>
      false;
}

class _BiometricVaultIconPainter extends CustomPainter {
  @override
  void paint(Canvas canvas, Size size) {
    final w = size.width;
    final h = size.height;

    final bodyRect = RRect.fromRectAndRadius(
      Rect.fromCenter(
        center: Offset(w * 0.50, h * 0.64),
        width: w * 0.42,
        height: h * 0.35,
      ),
      Radius.circular(w * 0.055),
    );
    final lockPath = Path()
      ..addRRect(bodyRect)
      ..moveTo(w * 0.36, h * 0.465)
      ..lineTo(w * 0.36, h * 0.31)
      ..arcToPoint(
        Offset(w * 0.64, h * 0.31),
        radius: Radius.circular(w * 0.14),
        clockwise: true,
      )
      ..lineTo(w * 0.64, h * 0.465)
      ..addOval(
        Rect.fromCircle(center: Offset(w * 0.50, h * 0.60), radius: w * 0.042),
      )
      ..moveTo(w * 0.50, h * 0.642)
      ..lineTo(w * 0.50, h * 0.73);

    _drawNeonCyanPath(canvas, lockPath, strokeWidth: 1.55);

    // Symmetrical left/right circuit traces ending in circular nodes
    final traces = Path();
    final List<Offset> nodeCenters = [];
    for (final double sign in const [-1.0, 1.0]) {
      final double edgeX = w * (0.50 + sign * 0.21);
      final double bendX = w * (0.50 + sign * 0.30);
      final double endDiagX = w * (0.50 + sign * 0.375);
      final double endMidX = w * (0.50 + sign * 0.39);

      traces
        ..moveTo(edgeX, h * 0.54)
        ..lineTo(bendX, h * 0.54)
        ..lineTo(endDiagX, h * 0.43)
        ..moveTo(edgeX, h * 0.64)
        ..lineTo(endMidX, h * 0.64)
        ..moveTo(edgeX, h * 0.74)
        ..lineTo(bendX, h * 0.74)
        ..lineTo(endDiagX, h * 0.85);

      nodeCenters.addAll([
        Offset(w * (0.50 + sign * 0.405), h * 0.40),
        Offset(w * (0.50 + sign * 0.425), h * 0.64),
        Offset(w * (0.50 + sign * 0.405), h * 0.88),
      ]);
    }

    _drawNeonCyanPath(canvas, traces, strokeWidth: 1.3);

    final nodeFill = Paint()
      ..color = const Color(0xFF061218)
      ..style = PaintingStyle.fill;
    final nodeStroke = Paint()
      ..color = const Color(0xFF00E5FF)
      ..style = PaintingStyle.stroke
      ..strokeWidth = 1.3;
    final double nodeRadius = w * 0.043;

    for (final center in nodeCenters) {
      canvas.drawCircle(center, nodeRadius, nodeFill);
      canvas.drawCircle(center, nodeRadius, nodeStroke);
    }
  }

  @override
  bool shouldRepaint(covariant _BiometricVaultIconPainter oldDelegate) =>
      false;
}
