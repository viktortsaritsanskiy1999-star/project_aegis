import 'dart:math';
import 'package:flutter/foundation.dart';
import 'package:image_picker/image_picker.dart';
import 'vitals_api_models.dart';

/// Raw answers submitted from the 17 Flutter anamnesis cards.
/// Matches backend AnamnesisQuestionnaireAnswers schema.
@immutable
class AnamnesisQuestionnaireAnswers {
  final String ageConfirmation;
  final String gender;
  final int age;
  final num height;
  final num weight;
  final String nicotineStatus;
  final String? nicotineYears;
  final String? nicotineFreq;
  final String alcoholStatus;
  final String? alcoholType;
  final String specFactors;
  final String sleepQuality;
  final String dietTypes;
  final String dietHabits;
  final String giSignals;
  final String workType;
  final String? workSchedule;
  final String? sportLevel;
  final String chronicDiseases;
  final String? oncoStatus;
  final String recentIllness;
  final String criticalInfections;
  final String heredityRisks;
  final String medications;
  final String? userTextMedications;
  final String? userTextHeredityRisks;
  final String? userTextChronicDiseases;
  final String? userTextRecentIllness;
  final String? userTextCriticalInfections;
  final String? userTextSpecFactors;
  final String? userTextDietHabits;
  final String? userTextGiSignals;

  // Stage 1 new fields
  final bool? ageConfirmedUnusual;
  final String? pregnancyStatus;
  final String? pregnancyTrimester;
  final num? pregnancyWeeks;
  final String? breastfeedingStatus;
  final bool? heightConfirmedUnusual;
  final bool? weightConfirmedUnusual;
  final String? weightChangeStatus;
  final num? weightChangeAmount;
  final String? weightChangeIntentional;
  final List<String>? nicotineProducts;
  final Map<String, String>? nicotineProductTenure;
  final String? nicotineCurrentFrequency;
  final Map<String, dynamic>? nicotineQuantities;
  final String? nicotineQuitWhen;
  final List<String>? alcoholTypes;
  final Map<String, String>? alcoholVolumes;
  final String? alcoholComment;
  final String? userTextAlcohol;
  final List<String>? substanceTypes;
  final String? substanceLastUse;
  final String? substanceNotes;

  // Stage 2 new fields
  final String? sleepDuration;
  final List<String>? sleepSymptoms;
  final String? sleepSchedule;
  final String? sleepScheduleNotes;
  final String? userTextSleep;
  final String? dietCustomDetails;
  final String? dietMealsPerDay;
  final String? dietSnacksPerDay;
  final List<String>? dietStaples;
  final List<String>? dietOccasionalFoods;
  final Map<String, String>? dietFoodFrequencies;
  final String? dietExcludedFoodsText;
  final String? dietDayDescription;
  final String? drinksTotalVolume;
  final List<String>? drinksTypes;
  final List<String>? drinksCoffeeTypes;
  final String? drinksCoffeeFrequency;
  final String? drinksCaffeineFrequency;
  final String? drinksDayDescription;
  final String? userTextDrinks;

  // Stage 3 new fields
  final List<String>? giSymptoms;
  final Map<String, Map<String, String>>? giSymptomDetails;
  final String? workOccupation;
  final String? workStress;
  final String? userTextWork;
  final String? activityDaysPerWeek;
  final String? activityDurationMinutes;
  final List<String>? activityTypes;
  final String? activityOtherDetails;
  final String? userTextSport;

  // Stage 4 new fields
  final List<String>? chronicCategories;
  final Map<String, Map<String, String>>? chronicConditionDetails;
  final List<String>? recentEvents;
  final Map<String, Map<String, String>>? recentEventDetails;
  final String? infectiousHistoryStatus;
  final List<String>? infectiousDiagnosed;
  final List<String>? infectiousTestedNegative;
  final String? infectiousLastTested;

  // Stage 5 new fields
  final String? familyHistoryStatus;
  final List<String>? familyHistoryRelatives;
  final Map<String, Map<String, dynamic>>? familyHistoryDetails;
  final String? medicationsStatus;
  final List<String>? medicationCategories;
  final Map<String, Map<String, String>>? medicationDetails;

  const AnamnesisQuestionnaireAnswers({
    required this.ageConfirmation,
    required this.gender,
    required this.age,
    required this.height,
    required this.weight,
    required this.nicotineStatus,
    this.nicotineYears,
    this.nicotineFreq,
    required this.alcoholStatus,
    this.alcoholType,
    required this.specFactors,
    required this.sleepQuality,
    required this.dietTypes,
    required this.dietHabits,
    required this.giSignals,
    required this.workType,
    this.workSchedule,
    this.sportLevel,
    required this.chronicDiseases,
    this.oncoStatus,
    required this.recentIllness,
    required this.criticalInfections,
    required this.heredityRisks,
    required this.medications,
    this.userTextMedications,
    this.userTextHeredityRisks,
    this.userTextChronicDiseases,
    this.userTextRecentIllness,
    this.userTextCriticalInfections,
    this.userTextSpecFactors,
    this.userTextDietHabits,
    this.userTextGiSignals,
    this.ageConfirmedUnusual,
    this.pregnancyStatus,
    this.pregnancyTrimester,
    this.pregnancyWeeks,
    this.breastfeedingStatus,
    this.heightConfirmedUnusual,
    this.weightConfirmedUnusual,
    this.weightChangeStatus,
    this.weightChangeAmount,
    this.weightChangeIntentional,
    this.nicotineProducts,
    this.nicotineProductTenure,
    this.nicotineCurrentFrequency,
    this.nicotineQuantities,
    this.nicotineQuitWhen,
    this.alcoholTypes,
    this.alcoholVolumes,
    this.alcoholComment,
    this.userTextAlcohol,
    this.substanceTypes,
    this.substanceLastUse,
    this.substanceNotes,
    this.sleepDuration,
    this.sleepSymptoms,
    this.sleepSchedule,
    this.sleepScheduleNotes,
    this.userTextSleep,
    this.dietCustomDetails,
    this.dietMealsPerDay,
    this.dietSnacksPerDay,
    this.dietStaples,
    this.dietOccasionalFoods,
    this.dietFoodFrequencies,
    this.dietExcludedFoodsText,
    this.dietDayDescription,
    this.drinksTotalVolume,
    this.drinksTypes,
    this.drinksCoffeeTypes,
    this.drinksCoffeeFrequency,
    this.drinksCaffeineFrequency,
    this.drinksDayDescription,
    this.userTextDrinks,
    this.giSymptoms,
    this.giSymptomDetails,
    this.workOccupation,
    this.workStress,
    this.userTextWork,
    this.activityDaysPerWeek,
    this.activityDurationMinutes,
    this.activityTypes,
    this.activityOtherDetails,
    this.userTextSport,
    this.chronicCategories,
    this.chronicConditionDetails,
    this.recentEvents,
    this.recentEventDetails,
    this.infectiousHistoryStatus,
    this.infectiousDiagnosed,
    this.infectiousTestedNegative,
    this.infectiousLastTested,
    this.familyHistoryStatus,
    this.familyHistoryRelatives,
    this.familyHistoryDetails,
    this.medicationsStatus,
    this.medicationCategories,
    this.medicationDetails,
  });

  factory AnamnesisQuestionnaireAnswers.fromMap(Map<String, dynamic> map) {
    return AnamnesisQuestionnaireAnswers(
      ageConfirmation: map['age_confirmation'] as String? ?? 'Confirmed',
      gender: map['gender'] as String? ?? 'Male',
      age: (map['age'] as num?)?.toInt() ?? 30,
      height: map['height'] as num? ?? 175,
      weight: map['weight'] as num? ?? 70,
      nicotineStatus: map['nicotine_status'] as String? ?? 'Non-user',
      nicotineYears: map['nicotine_years'] as String?,
      nicotineFreq: map['nicotine_freq'] as String?,
      alcoholStatus: map['alcohol_status'] as String? ?? 'Non-drinker',
      alcoholType: map['alcohol_type'] as String?,
      specFactors: map['spec_factors'] as String? ?? 'None',
      sleepQuality: map['sleep_quality'] as String? ?? 'Normal',
      dietTypes: map['diet_types'] as String? ?? 'Balanced',
      dietHabits: map['diet_habits'] as String? ?? 'Regular',
      giSignals: map['gi_signals'] as String? ?? 'None',
      workType: map['work_type'] as String? ?? 'Sedentary',
      workSchedule: map['work_schedule'] as String?,
      sportLevel: map['sport_level'] as String?,
      chronicDiseases: map['chronic_diseases'] as String? ?? 'None',
      oncoStatus: map['onco_status'] as String?,
      recentIllness: map['recent_illness'] as String? ?? 'None',
      criticalInfections: map['critical_infections'] as String? ?? 'None',
      heredityRisks: map['heredity_risks'] as String? ?? 'None',
      medications: map['medications'] as String? ?? 'None',
      userTextMedications: map['user_text_medications'] as String?,
      userTextHeredityRisks: map['user_text_heredity_risks'] as String?,
      userTextChronicDiseases: map['user_text_chronic_diseases'] as String?,
      userTextRecentIllness: map['user_text_recent_illness'] as String?,
      userTextCriticalInfections: map['user_text_critical_infections'] as String?,
      userTextSpecFactors: map['user_text_spec_factors'] as String?,
      userTextDietHabits: map['user_text_diet_habits'] as String?,
      userTextGiSignals: map['user_text_gi_signals'] as String?,
      ageConfirmedUnusual: map['age_confirmed_unusual'] as bool?,
      pregnancyStatus: map['pregnancy_status'] as String?,
      pregnancyTrimester: map['pregnancy_trimester'] as String?,
      pregnancyWeeks: map['pregnancy_weeks'] as num?,
      breastfeedingStatus: map['breastfeeding_status'] as String?,
      heightConfirmedUnusual: map['height_confirmed_unusual'] as bool?,
      weightConfirmedUnusual: map['weight_confirmed_unusual'] as bool?,
      weightChangeStatus: map['weight_change_status'] as String?,
      weightChangeAmount: map['weight_change_amount'] as num?,
      weightChangeIntentional: map['weight_change_intentional'] as String?,
      nicotineProducts: (map['nicotine_products'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      nicotineProductTenure: (map['nicotine_product_tenure'] as Map<dynamic, dynamic>?)?.map((k, v) => MapEntry(k.toString(), v.toString())),
      nicotineCurrentFrequency: map['nicotine_current_frequency'] as String?,
      nicotineQuantities: map['nicotine_quantities'] != null ? Map<String, dynamic>.from(map['nicotine_quantities'] as Map) : null,
      nicotineQuitWhen: map['nicotine_quit_when'] as String?,
      alcoholTypes: (map['alcohol_types'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      alcoholVolumes: (map['alcohol_volumes'] as Map<dynamic, dynamic>?)?.map((k, v) => MapEntry(k.toString(), v.toString())),
      alcoholComment: map['alcohol_comment'] as String?,
      userTextAlcohol: map['user_text_alcohol'] as String?,
      substanceTypes: (map['substance_types'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      substanceLastUse: map['substance_last_use'] as String?,
      substanceNotes: map['substance_notes'] as String?,
      sleepDuration: map['sleep_duration'] as String?,
      sleepSymptoms: (map['sleep_symptoms'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      sleepSchedule: map['sleep_schedule'] as String?,
      sleepScheduleNotes: map['sleep_schedule_notes'] as String?,
      userTextSleep: map['user_text_sleep'] as String?,
      dietCustomDetails: map['diet_custom_details'] as String?,
      dietMealsPerDay: map['diet_meals_per_day'] as String?,
      dietSnacksPerDay: map['diet_snacks_per_day'] as String?,
      dietStaples: (map['diet_staples'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      dietOccasionalFoods: (map['diet_occasional_foods'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      dietFoodFrequencies: (map['diet_food_frequencies'] as Map<dynamic, dynamic>?)?.map((k, v) => MapEntry(k.toString(), v.toString())),
      dietExcludedFoodsText: map['diet_excluded_foods_text'] as String?,
      dietDayDescription: map['diet_day_description'] as String?,
      drinksTotalVolume: map['drinks_total_volume'] as String?,
      drinksTypes: (map['drinks_types'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      drinksCoffeeTypes: (map['drinks_coffee_types'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      drinksCoffeeFrequency: map['drinks_coffee_frequency'] as String?,
      drinksCaffeineFrequency: map['drinks_caffeine_frequency'] as String?,
      drinksDayDescription: map['drinks_day_description'] as String?,
      userTextDrinks: map['user_text_drinks'] as String?,
      giSymptoms: (map['gi_symptoms'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      giSymptomDetails: (map['gi_symptom_details'] as Map<dynamic, dynamic>?)?.map(
        (k, v) => MapEntry(
          k.toString(),
          (v as Map<dynamic, dynamic>).map((ik, iv) => MapEntry(ik.toString(), iv.toString())),
        ),
      ),
      workOccupation: map['work_occupation'] as String?,
      workStress: map['work_stress'] as String?,
      userTextWork: map['user_text_work'] as String?,
      activityDaysPerWeek: map['activity_days_per_week'] as String?,
      activityDurationMinutes: map['activity_duration_minutes'] as String?,
      activityTypes: (map['activity_types'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      activityOtherDetails: map['activity_other_details'] as String?,
      userTextSport: map['user_text_sport'] as String?,
      chronicCategories: (map['chronic_categories'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      chronicConditionDetails: (map['chronic_condition_details'] as Map<dynamic, dynamic>?)?.map(
        (k, v) => MapEntry(
          k.toString(),
          (v as Map<dynamic, dynamic>).map((ik, iv) => MapEntry(ik.toString(), iv.toString())),
        ),
      ),
      recentEvents: (map['recent_events'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      recentEventDetails: (map['recent_event_details'] as Map<dynamic, dynamic>?)?.map(
        (k, v) => MapEntry(
          k.toString(),
          (v as Map<dynamic, dynamic>).map((ik, iv) => MapEntry(ik.toString(), iv.toString())),
        ),
      ),
      infectiousHistoryStatus: map['infectious_history_status'] as String?,
      infectiousDiagnosed: (map['infectious_diagnosed'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      infectiousTestedNegative: (map['infectious_tested_negative'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      infectiousLastTested: map['infectious_last_tested'] as String?,
      familyHistoryStatus: map['family_history_status'] as String?,
      familyHistoryRelatives: (map['family_history_relatives'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      familyHistoryDetails: (map['family_history_details'] as Map<dynamic, dynamic>?)?.map((k, v) {
        final rawInner = v as Map<dynamic, dynamic>;
        final normalized = <String, dynamic>{};
        if (rawInner['conditions'] is List) {
          normalized['conditions'] = (rawInner['conditions'] as List<dynamic>).map((e) => e.toString()).toList();
        }
        if (rawInner['relationship_detail'] != null) {
          normalized['relationship_detail'] = rawInner['relationship_detail'].toString();
        }
        if (rawInner['details'] != null) {
          normalized['details'] = rawInner['details'].toString();
        }
        return MapEntry(k.toString(), normalized);
      }),
      medicationsStatus: map['medications_status'] as String?,
      medicationCategories: (map['medication_categories'] as List<dynamic>?)?.map((e) => e.toString()).toList(),
      medicationDetails: (map['medication_details'] as Map<dynamic, dynamic>?)?.map(
        (k, v) => MapEntry(
          k.toString(),
          (v as Map<dynamic, dynamic>).map((ik, iv) => MapEntry(ik.toString(), iv.toString())),
        ),
      ),
    );
  }

  Map<String, dynamic> toJson() {
    final map = <String, dynamic>{
      'age_confirmation': ageConfirmation,
      'gender': gender,
      'age': age,
      'height': height,
      'weight': weight,
      'nicotine_status': nicotineStatus,
      'alcohol_status': alcoholStatus,
      'spec_factors': specFactors,
      'sleep_quality': sleepQuality,
      'diet_types': dietTypes,
      'diet_habits': dietHabits,
      'gi_signals': giSignals,
      'work_type': workType,
      'chronic_diseases': chronicDiseases,
      'recent_illness': recentIllness,
      'critical_infections': criticalInfections,
      'heredity_risks': heredityRisks,
      'medications': medications,
    };
    if (nicotineYears != null) map['nicotine_years'] = nicotineYears;
    if (nicotineFreq != null) map['nicotine_freq'] = nicotineFreq;
    if (alcoholType != null) map['alcohol_type'] = alcoholType;
    if (workSchedule != null) map['work_schedule'] = workSchedule;
    if (sportLevel != null) map['sport_level'] = sportLevel;
    if (oncoStatus != null) map['onco_status'] = oncoStatus;
    if (userTextMedications != null) map['user_text_medications'] = userTextMedications;
    if (userTextHeredityRisks != null) map['user_text_heredity_risks'] = userTextHeredityRisks;
    if (userTextChronicDiseases != null) map['user_text_chronic_diseases'] = userTextChronicDiseases;
    if (userTextRecentIllness != null) map['user_text_recent_illness'] = userTextRecentIllness;
    if (userTextCriticalInfections != null) map['user_text_critical_infections'] = userTextCriticalInfections;
    if (userTextSpecFactors != null) map['user_text_spec_factors'] = userTextSpecFactors;
    if (userTextDietHabits != null) map['user_text_diet_habits'] = userTextDietHabits;
    if (userTextGiSignals != null) map['user_text_gi_signals'] = userTextGiSignals;
    if (ageConfirmedUnusual != null) map['age_confirmed_unusual'] = ageConfirmedUnusual;
    if (pregnancyStatus != null) map['pregnancy_status'] = pregnancyStatus;
    if (pregnancyTrimester != null) map['pregnancy_trimester'] = pregnancyTrimester;
    if (pregnancyWeeks != null) map['pregnancy_weeks'] = pregnancyWeeks;
    if (breastfeedingStatus != null) map['breastfeeding_status'] = breastfeedingStatus;
    if (heightConfirmedUnusual != null) map['height_confirmed_unusual'] = heightConfirmedUnusual;
    if (weightConfirmedUnusual != null) map['weight_confirmed_unusual'] = weightConfirmedUnusual;
    if (weightChangeStatus != null) map['weight_change_status'] = weightChangeStatus;
    if (weightChangeAmount != null) map['weight_change_amount'] = weightChangeAmount;
    if (weightChangeIntentional != null) map['weight_change_intentional'] = weightChangeIntentional;
    if (nicotineProducts != null) map['nicotine_products'] = nicotineProducts;
    if (nicotineProductTenure != null) map['nicotine_product_tenure'] = nicotineProductTenure;
    if (nicotineCurrentFrequency != null) map['nicotine_current_frequency'] = nicotineCurrentFrequency;
    if (nicotineQuantities != null) map['nicotine_quantities'] = nicotineQuantities;
    if (nicotineQuitWhen != null) map['nicotine_quit_when'] = nicotineQuitWhen;
    if (alcoholTypes != null) map['alcohol_types'] = alcoholTypes;
    if (alcoholVolumes != null) map['alcohol_volumes'] = alcoholVolumes;
    if (alcoholComment != null) map['alcohol_comment'] = alcoholComment;
    if (userTextAlcohol != null) map['user_text_alcohol'] = userTextAlcohol;
    if (substanceTypes != null) map['substance_types'] = substanceTypes;
    if (substanceLastUse != null) map['substance_last_use'] = substanceLastUse;
    if (substanceNotes != null) map['substance_notes'] = substanceNotes;
    if (sleepDuration != null) map['sleep_duration'] = sleepDuration;
    if (sleepSymptoms != null) map['sleep_symptoms'] = sleepSymptoms;
    if (sleepSchedule != null) map['sleep_schedule'] = sleepSchedule;
    if (sleepScheduleNotes != null) map['sleep_schedule_notes'] = sleepScheduleNotes;
    if (userTextSleep != null) map['user_text_sleep'] = userTextSleep;
    if (dietCustomDetails != null) map['diet_custom_details'] = dietCustomDetails;
    if (dietMealsPerDay != null) map['diet_meals_per_day'] = dietMealsPerDay;
    if (dietSnacksPerDay != null) map['diet_snacks_per_day'] = dietSnacksPerDay;
    if (dietStaples != null) map['diet_staples'] = dietStaples;
    if (dietOccasionalFoods != null) map['diet_occasional_foods'] = dietOccasionalFoods;
    if (dietFoodFrequencies != null) map['diet_food_frequencies'] = dietFoodFrequencies;
    if (dietExcludedFoodsText != null) map['diet_excluded_foods_text'] = dietExcludedFoodsText;
    if (dietDayDescription != null) map['diet_day_description'] = dietDayDescription;
    if (drinksTotalVolume != null) map['drinks_total_volume'] = drinksTotalVolume;
    if (drinksTypes != null) map['drinks_types'] = drinksTypes;
    if (drinksCoffeeTypes != null) map['drinks_coffee_types'] = drinksCoffeeTypes;
    if (drinksCoffeeFrequency != null) map['drinks_coffee_frequency'] = drinksCoffeeFrequency;
    if (drinksCaffeineFrequency != null) map['drinks_caffeine_frequency'] = drinksCaffeineFrequency;
    if (drinksDayDescription != null) map['drinks_day_description'] = drinksDayDescription;
    if (userTextDrinks != null) map['user_text_drinks'] = userTextDrinks;
    if (giSymptoms != null) map['gi_symptoms'] = giSymptoms;
    if (giSymptomDetails != null) map['gi_symptom_details'] = giSymptomDetails;
    if (workOccupation != null) map['work_occupation'] = workOccupation;
    if (workStress != null) map['work_stress'] = workStress;
    if (userTextWork != null) map['user_text_work'] = userTextWork;
    if (activityDaysPerWeek != null) map['activity_days_per_week'] = activityDaysPerWeek;
    if (activityDurationMinutes != null) map['activity_duration_minutes'] = activityDurationMinutes;
    if (activityTypes != null) map['activity_types'] = activityTypes;
    if (activityOtherDetails != null) map['activity_other_details'] = activityOtherDetails;
    if (userTextSport != null) map['user_text_sport'] = userTextSport;
    if (chronicCategories != null) map['chronic_categories'] = chronicCategories;
    if (chronicConditionDetails != null) map['chronic_condition_details'] = chronicConditionDetails;
    if (recentEvents != null) map['recent_events'] = recentEvents;
    if (recentEventDetails != null) map['recent_event_details'] = recentEventDetails;
    if (infectiousHistoryStatus != null) map['infectious_history_status'] = infectiousHistoryStatus;
    if (infectiousDiagnosed != null) map['infectious_diagnosed'] = infectiousDiagnosed;
    if (infectiousTestedNegative != null) map['infectious_tested_negative'] = infectiousTestedNegative;
    if (infectiousLastTested != null) map['infectious_last_tested'] = infectiousLastTested;
    if (familyHistoryStatus != null) map['family_history_status'] = familyHistoryStatus;
    if (familyHistoryRelatives != null) map['family_history_relatives'] = familyHistoryRelatives;
    if (familyHistoryDetails != null) map['family_history_details'] = familyHistoryDetails;
    if (medicationsStatus != null) map['medications_status'] = medicationsStatus;
    if (medicationCategories != null) map['medication_categories'] = medicationCategories;
    if (medicationDetails != null) map['medication_details'] = medicationDetails;
    return map;
  }
}

/// Request payload for submitting anamnesis answers.
/// Matches backend ClientAnamnesisIntakeRequest schema.
/// Strictly excludes client-side cycle assignment: server resolves active cycle for authenticated DeviceSession.
@immutable
class AnamnesisIntakeRequest {
  final AnamnesisQuestionnaireAnswers answers;

  const AnamnesisIntakeRequest({
    required this.answers,
  });

  Map<String, dynamic> toJson() => {
    'answers': answers.toJson(),
  };

  factory AnamnesisIntakeRequest.fromJson(Map<String, dynamic> json) {
    return AnamnesisIntakeRequest(
      answers: AnamnesisQuestionnaireAnswers.fromMap(
        Map<String, dynamic>.from(json['answers'] as Map? ?? {}),
      ),
    );
  }
}

/// Confirmation response after submitting raw anamnesis questionnaire.
/// Matches backend AnamnesisIntakeClientResponse schema.
@immutable
class AnamnesisIntakeClientResponse {
  final String cycleId;
  final String status;
  final int intakeVersion;
  final String createdAtUtc;
  final String? payloadHash;
  final bool idempotentReplay;
  final String privacyNotice;

  const AnamnesisIntakeClientResponse({
    required this.cycleId,
    this.status = 'processed',
    required this.intakeVersion,
    required this.createdAtUtc,
    this.payloadHash,
    this.idempotentReplay = false,
    this.privacyNotice =
        'Anamnesis processed in strict blind mode; raw answers stored securely under server_only privacy level.',
  });

  factory AnamnesisIntakeClientResponse.fromJson(Map<String, dynamic> json) {
    return AnamnesisIntakeClientResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      status: json['status'] as String? ?? 'processed',
      intakeVersion: (json['intake_version'] as num?)?.toInt() ?? 1,
      createdAtUtc: json['created_at_utc'] as String? ?? '',
      payloadHash: json['payload_hash'] as String?,
      idempotentReplay: json['idempotent_replay'] == true,
      privacyNotice: json['privacy_notice'] as String? ?? '',
    );
  }

  Map<String, dynamic> toJson() => {
    'cycle_id': cycleId,
    'status': status,
    'intake_version': intakeVersion,
    'created_at_utc': createdAtUtc,
    if (payloadHash != null) 'payload_hash': payloadHash,
    'idempotent_replay': idempotentReplay,
    'privacy_notice': privacyNotice,
  };
}

/// Client-safe view of active referral status without internal clinical reasoning.
/// Matches backend ClientReferralStatus schema.
@immutable
class ClientReferralStatus {
  final bool hasActiveReferral;
  final String status;
  final String documentGenerationState;
  final String? urgency;
  final List<String> targetSpecialties;
  final String? clinicalReasonSummary;
  final String? documentReportId;
  final String? createdAtUtc;

  const ClientReferralStatus({
    this.hasActiveReferral = false,
    this.status = 'none',
    this.documentGenerationState = 'none',
    this.urgency,
    this.targetSpecialties = const [],
    this.clinicalReasonSummary,
    this.documentReportId,
    this.createdAtUtc,
  });

  factory ClientReferralStatus.fromJson(Map<String, dynamic> json) {
    return ClientReferralStatus(
      hasActiveReferral: json['has_active_referral'] == true,
      status: json['status'] as String? ?? 'none',
      documentGenerationState: json['document_generation_state'] as String? ?? 'none',
      urgency: json['urgency'] as String?,
      targetSpecialties: (json['target_specialties'] as List<dynamic>?)
              ?.map((e) => e.toString())
              .toList() ??
          const [],
      clinicalReasonSummary: json['clinical_reason_summary'] as String?,
      documentReportId: json['document_report_id'] as String?,
      createdAtUtc: json['created_at_utc'] as String?,
    );
  }

  Map<String, dynamic> toJson() => {
    'has_active_referral': hasActiveReferral,
    'status': status,
    'document_generation_state': documentGenerationState,
    if (urgency != null) 'urgency': urgency,
    'target_specialties': targetSpecialties,
    if (clinicalReasonSummary != null) 'clinical_reason_summary': clinicalReasonSummary,
    if (documentReportId != null) 'document_report_id': documentReportId,
    if (createdAtUtc != null) 'created_at_utc': createdAtUtc,
  };
}

/// Clinical pipeline readiness status summary for the authenticated patient.
/// Matches backend ClientCascadeStatusResponse schema.
@immutable
class ClientCascadeStatusResponse {
  final String patientId;
  final String deviceId;
  final bool hasActiveCycle;
  final String? activeCycleId;
  final bool hasPreparatoryAnamnesis;
  final bool? hasPreparatoryVitals;
  final bool hasPreparatoryLabs;
  final bool hasPreparatoryEcg;
  final bool? isConsiliumReady;
  final List<String> consiliumMissingRequirements;
  final bool isPrimaryConsiliumCompleted;
  final bool hasUnreviewedLabChanges;
  final String? currentWeeklySprintId;
  final int? weeklySprintNumber;
  final bool isWeeklyConsiliumCompleted;
  final bool canStartNextSprint;
  final String? nextSprintId;
  final int? currentCalendarWeek;
  final int? currentCalendarDay;
  final bool hasUnansweredRoutineQuestion;
  final String? activeRoutineQuestionId;
  final String? activeRoutineQuestionText;
  final int routineQuestionRemindersCount;
  final bool canSendRoutineReminder;
  final String? latestCuratorMessageId;
  final bool hasActiveReferral;
  final ClientReferralStatus referralStatus;
  final bool isNeoReassessment;
  final String? reassessmentStatus;
  final String? activeCycleStatus;
  final String? previousCycleId;
  final bool isM1InFlight;
  final int? preparatoryAnamnesisVersion;
  final String? preparatoryAnamnesisPayloadHash;
  final String? inFlightM1PayloadHash;
  final String? m1LeaseExpiresAtUtc;
  final bool isEcgInFlight;
  final int? preparatoryEcgVersion;
  final String? preparatoryEcgReportId;
  final String? preparatoryEcgImageHash;
  final String? preparatoryEcgIdempotencyKey;
  final String? inFlightEcgImageHash;
  final String? inFlightEcgIdempotencyKey;
  final String? ecgLeaseExpiresAtUtc;
  final int? telemetryEcgAttemptsUsed;
  final int? telemetryEcgAttemptsMax;
  final int? telemetryEcgAttemptsRemaining;
  final bool isLabOcrInFlight;
  final int? preparatoryLabsVersion;
  final String? preparatoryLabsReportId;
  final String? preparatoryLabsOperationId;
  final String? preparatoryLabsDocumentFingerprint;
  final String? preparatoryLabsIdempotencyKey;
  final String? inFlightLabOcrOperationId;
  final String? inFlightLabOcrDocumentFingerprint;
  final String? inFlightLabOcrIdempotencyKey;
  final String? labOcrLeaseExpiresAtUtc;
  final bool isPrimaryConsiliumInFlight;
  final String primaryConsiliumStatus;
  final String primaryConsiliumStage;
  final List<String> primaryConsiliumCompletedSpecialists;
  final int primaryConsiliumTotalSpecialists;
  final bool primaryConsiliumDeputyCompleted;
  final bool primaryConsiliumChiefCompleted;
  final String? primaryConsiliumFailedStage;
  final String? primaryConsiliumErrorCode;
  final String? primaryConsiliumInFlightIdempotencyKey;
  final String? primaryConsiliumLastIdempotencyKey;
  final String? primaryConsiliumLeaseExpiresAtUtc;
  final String? primaryConsiliumUpdatedAtUtc;

  /// True when a Neo Reassessment cycle has finished `run-primary` (`prepared`)
  /// and is awaiting `activate-neo` (`prepared != completed`).
  bool get isNeoPreparedAwaitingActivation =>
      isNeoReassessment &&
      !isPrimaryConsiliumCompleted &&
      (reassessmentStatus == 'prepared' || primaryConsiliumStatus == 'prepared');

  /// True when the latest Primary Consilium attempt terminated in `failed` or `interrupted`.
  bool get isPrimaryConsiliumFailedOrInterrupted =>
      primaryConsiliumStatus == 'failed' ||
      primaryConsiliumStatus == 'interrupted';

  const ClientCascadeStatusResponse({
    required this.patientId,
    required this.deviceId,
    required this.hasActiveCycle,
    this.activeCycleId,
    this.hasPreparatoryAnamnesis = false,
    this.hasPreparatoryVitals,
    this.hasPreparatoryLabs = false,
    this.hasPreparatoryEcg = false,
    this.isConsiliumReady,
    this.consiliumMissingRequirements = const [],
    this.isPrimaryConsiliumCompleted = false,
    this.hasUnreviewedLabChanges = false,
    this.currentWeeklySprintId,
    this.weeklySprintNumber,
    this.isWeeklyConsiliumCompleted = false,
    this.canStartNextSprint = false,
    this.nextSprintId,
    this.currentCalendarWeek,
    this.currentCalendarDay,
    this.hasUnansweredRoutineQuestion = false,
    this.activeRoutineQuestionId,
    this.activeRoutineQuestionText,
    this.routineQuestionRemindersCount = 0,
    this.canSendRoutineReminder = false,
    this.latestCuratorMessageId,
    this.hasActiveReferral = false,
    this.referralStatus = const ClientReferralStatus(),
    this.isNeoReassessment = false,
    this.reassessmentStatus,
    this.activeCycleStatus,
    this.previousCycleId,
    this.isM1InFlight = false,
    this.preparatoryAnamnesisVersion,
    this.preparatoryAnamnesisPayloadHash,
    this.inFlightM1PayloadHash,
    this.m1LeaseExpiresAtUtc,
    this.isEcgInFlight = false,
    this.preparatoryEcgVersion,
    this.preparatoryEcgReportId,
    this.preparatoryEcgImageHash,
    this.preparatoryEcgIdempotencyKey,
    this.inFlightEcgImageHash,
    this.inFlightEcgIdempotencyKey,
    this.ecgLeaseExpiresAtUtc,
    this.telemetryEcgAttemptsUsed,
    this.telemetryEcgAttemptsMax,
    this.telemetryEcgAttemptsRemaining,
    this.isLabOcrInFlight = false,
    this.preparatoryLabsVersion,
    this.preparatoryLabsReportId,
    this.preparatoryLabsOperationId,
    this.preparatoryLabsDocumentFingerprint,
    this.preparatoryLabsIdempotencyKey,
    this.inFlightLabOcrOperationId,
    this.inFlightLabOcrDocumentFingerprint,
    this.inFlightLabOcrIdempotencyKey,
    this.labOcrLeaseExpiresAtUtc,
    this.isPrimaryConsiliumInFlight = false,
    this.primaryConsiliumStatus = 'idle',
    this.primaryConsiliumStage = 'idle',
    this.primaryConsiliumCompletedSpecialists = const [],
    this.primaryConsiliumTotalSpecialists = 8,
    this.primaryConsiliumDeputyCompleted = false,
    this.primaryConsiliumChiefCompleted = false,
    this.primaryConsiliumFailedStage,
    this.primaryConsiliumErrorCode,
    this.primaryConsiliumInFlightIdempotencyKey,
    this.primaryConsiliumLastIdempotencyKey,
    this.primaryConsiliumLeaseExpiresAtUtc,
    this.primaryConsiliumUpdatedAtUtc,
  });

  factory ClientCascadeStatusResponse.fromJson(Map<String, dynamic> json) {
    final bool isCompleted = json['is_primary_consilium_completed'] == true;
    final bool isNeo = json['is_neo_reassessment'] == true;
    final String? reassessStatus = json['reassessment_status'] as String?;
    final bool isInFlight = json['is_primary_consilium_in_flight'] == true;
    final String? rawPrimaryStatus =
        json['primary_consilium_status']?.toString().trim();
    final String resolvedPrimaryStatus =
        (rawPrimaryStatus != null && rawPrimaryStatus.isNotEmpty)
            ? rawPrimaryStatus
            : (isInFlight
                ? 'in_flight'
                : (isNeo && reassessStatus == 'prepared' && !isCompleted
                    ? 'prepared'
                    : (isCompleted ? 'completed' : 'idle')));
    final String? rawPrimaryStage =
        json['primary_consilium_stage']?.toString().trim();
    final String resolvedPrimaryStage =
        (rawPrimaryStage != null && rawPrimaryStage.isNotEmpty)
            ? rawPrimaryStage
            : (isInFlight ? 'specialists_running' : resolvedPrimaryStatus);
    final rawSpecs = json['primary_consilium_completed_specialists'];
    final List<String> completedSpecs = rawSpecs is List
        ? rawSpecs
            .map((e) => e?.toString().trim() ?? '')
            .where((s) => s.isNotEmpty)
            .toList(growable: false)
        : (isCompleted || (isNeo && reassessStatus == 'prepared')
            ? const [
                'cvs',
                'gi_tract',
                'respiratory',
                'nervous',
                'musculoskeletal',
                'kidneys',
                'immune',
                'endocrine',
              ]
            : const []);
    final bool hasDeputyFlag =
        json.containsKey('primary_consilium_deputy_completed');
    final bool deputyDone = hasDeputyFlag
        ? json['primary_consilium_deputy_completed'] == true
        : (isCompleted || (isNeo && reassessStatus == 'prepared'));
    final bool hasChiefFlag =
        json.containsKey('primary_consilium_chief_completed');
    final bool chiefDone = hasChiefFlag
        ? json['primary_consilium_chief_completed'] == true
        : (isCompleted || (isNeo && reassessStatus == 'prepared'));

    final rawMissingReqs = json['consilium_missing_requirements'];
    final List<String> missingReqs = rawMissingReqs is List
        ? rawMissingReqs
            .map((e) => e?.toString().trim() ?? '')
            .where((s) => s.isNotEmpty)
            .toList(growable: false)
        : const [];

    return ClientCascadeStatusResponse(
      patientId: json['patient_id'] as String? ?? '',
      deviceId: json['device_id'] as String? ?? '',
      hasActiveCycle: json['has_active_cycle'] == true,
      activeCycleId: json['active_cycle_id'] as String?,
      hasPreparatoryAnamnesis: json['has_preparatory_anamnesis'] == true,
      hasPreparatoryVitals: json.containsKey('has_preparatory_vitals')
          ? json['has_preparatory_vitals'] == true
          : null,
      hasPreparatoryLabs: json['has_preparatory_labs'] == true,
      hasPreparatoryEcg: json['has_preparatory_ecg'] == true,
      isConsiliumReady: json.containsKey('is_consilium_ready')
          ? json['is_consilium_ready'] == true
          : null,
      consiliumMissingRequirements: missingReqs,
      isPrimaryConsiliumCompleted: isCompleted,
      hasUnreviewedLabChanges: json['has_unreviewed_lab_changes'] == true,
      currentWeeklySprintId: json['current_weekly_sprint_id'] as String?,
      weeklySprintNumber: (json['weekly_sprint_number'] as num?)?.toInt(),
      isWeeklyConsiliumCompleted: json['is_weekly_consilium_completed'] == true,
      canStartNextSprint: json['can_start_next_sprint'] == true,
      nextSprintId: json['next_sprint_id'] as String?,
      currentCalendarWeek: (json['current_calendar_week'] as num?)?.toInt(),
      currentCalendarDay: (json['current_calendar_day'] as num?)?.toInt(),
      hasUnansweredRoutineQuestion: json['has_unanswered_routine_question'] == true,
      activeRoutineQuestionId: json['active_routine_question_id'] as String?,
      activeRoutineQuestionText: json['active_routine_question_text'] as String?,
      routineQuestionRemindersCount: (json['routine_question_reminders_count'] as num?)?.toInt() ?? 0,
      canSendRoutineReminder: json['can_send_routine_reminder'] == true,
      latestCuratorMessageId: (() {
        final raw = json['latest_curator_message_id']?.toString().trim();
        return (raw != null && raw.isNotEmpty) ? raw : null;
      })(),
      hasActiveReferral: json['has_active_referral'] == true,
      referralStatus: json['referral_status'] is Map
          ? ClientReferralStatus.fromJson(Map<String, dynamic>.from(json['referral_status'] as Map))
          : const ClientReferralStatus(),
      isNeoReassessment: isNeo,
      reassessmentStatus: reassessStatus,
      activeCycleStatus: json['active_cycle_status'] as String?,
      previousCycleId: (() {
        final raw = json['previous_cycle_id']?.toString().trim();
        return (raw != null && raw.isNotEmpty) ? raw : null;
      })(),
      isM1InFlight: json['is_m1_in_flight'] == true,
      preparatoryAnamnesisVersion:
          (json['preparatory_anamnesis_version'] as num?)?.toInt(),
      preparatoryAnamnesisPayloadHash:
          json['preparatory_anamnesis_payload_hash'] as String?,
      inFlightM1PayloadHash: json['in_flight_m1_payload_hash'] as String?,
      m1LeaseExpiresAtUtc: json['m1_lease_expires_at_utc'] as String?,
      isEcgInFlight: json['is_ecg_in_flight'] == true,
      preparatoryEcgVersion: (json['preparatory_ecg_version'] as num?)?.toInt(),
      preparatoryEcgReportId: json['preparatory_ecg_report_id'] as String?,
      preparatoryEcgImageHash: json['preparatory_ecg_image_hash'] as String?,
      preparatoryEcgIdempotencyKey:
          json['preparatory_ecg_idempotency_key'] as String?,
      inFlightEcgImageHash: json['in_flight_ecg_image_hash'] as String?,
      inFlightEcgIdempotencyKey:
          json['in_flight_ecg_idempotency_key'] as String?,
      ecgLeaseExpiresAtUtc: json['ecg_lease_expires_at_utc'] as String?,
      telemetryEcgAttemptsUsed:
          (json['telemetry_ecg_attempts_used'] as num?)?.toInt(),
      telemetryEcgAttemptsMax:
          (json['telemetry_ecg_attempts_max'] as num?)?.toInt(),
      telemetryEcgAttemptsRemaining:
          (json['telemetry_ecg_attempts_remaining'] as num?)?.toInt(),
      isLabOcrInFlight: json['is_lab_ocr_in_flight'] == true,
      preparatoryLabsVersion:
          (json['preparatory_labs_version'] as num?)?.toInt(),
      preparatoryLabsReportId: json['preparatory_labs_report_id'] as String?,
      preparatoryLabsOperationId:
          json['preparatory_labs_operation_id'] as String?,
      preparatoryLabsDocumentFingerprint:
          json['preparatory_labs_document_fingerprint'] as String?,
      preparatoryLabsIdempotencyKey:
          json['preparatory_labs_idempotency_key'] as String?,
      inFlightLabOcrOperationId:
          json['in_flight_lab_ocr_operation_id'] as String?,
      inFlightLabOcrDocumentFingerprint:
          json['in_flight_lab_ocr_document_fingerprint'] as String?,
      inFlightLabOcrIdempotencyKey:
          json['in_flight_lab_ocr_idempotency_key'] as String?,
      labOcrLeaseExpiresAtUtc: json['lab_ocr_lease_expires_at_utc'] as String?,
      isPrimaryConsiliumInFlight: isInFlight,
      primaryConsiliumStatus: resolvedPrimaryStatus,
      primaryConsiliumStage: resolvedPrimaryStage,
      primaryConsiliumCompletedSpecialists: completedSpecs,
      primaryConsiliumTotalSpecialists:
          (json['primary_consilium_total_specialists'] as num?)?.toInt() ?? 8,
      primaryConsiliumDeputyCompleted: deputyDone,
      primaryConsiliumChiefCompleted: chiefDone,
      primaryConsiliumFailedStage:
          json['primary_consilium_failed_stage'] as String?,
      primaryConsiliumErrorCode:
          json['primary_consilium_error_code'] as String?,
      primaryConsiliumInFlightIdempotencyKey:
          json['primary_consilium_in_flight_idempotency_key'] as String?,
      primaryConsiliumLastIdempotencyKey:
          json['primary_consilium_last_idempotency_key'] as String?,
      primaryConsiliumLeaseExpiresAtUtc:
          json['primary_consilium_lease_expires_at_utc'] as String?,
      primaryConsiliumUpdatedAtUtc:
          json['primary_consilium_updated_at_utc'] as String?,
    );
  }

  Map<String, dynamic> toJson() => {
    'patient_id': patientId,
    'device_id': deviceId,
    'has_active_cycle': hasActiveCycle,
    if (activeCycleId != null) 'active_cycle_id': activeCycleId,
    'has_preparatory_anamnesis': hasPreparatoryAnamnesis,
    if (hasPreparatoryVitals != null)
      'has_preparatory_vitals': hasPreparatoryVitals,
    'has_preparatory_labs': hasPreparatoryLabs,
    'has_preparatory_ecg': hasPreparatoryEcg,
    if (isConsiliumReady != null) 'is_consilium_ready': isConsiliumReady,
    if (consiliumMissingRequirements.isNotEmpty)
      'consilium_missing_requirements': consiliumMissingRequirements,
    'is_primary_consilium_completed': isPrimaryConsiliumCompleted,
    'has_unreviewed_lab_changes': hasUnreviewedLabChanges,
    if (currentWeeklySprintId != null) 'current_weekly_sprint_id': currentWeeklySprintId,
    if (weeklySprintNumber != null) 'weekly_sprint_number': weeklySprintNumber,
    'is_weekly_consilium_completed': isWeeklyConsiliumCompleted,
    'can_start_next_sprint': canStartNextSprint,
    if (nextSprintId != null) 'next_sprint_id': nextSprintId,
    if (currentCalendarWeek != null) 'current_calendar_week': currentCalendarWeek,
    if (currentCalendarDay != null) 'current_calendar_day': currentCalendarDay,
    'has_unanswered_routine_question': hasUnansweredRoutineQuestion,
    if (activeRoutineQuestionId != null) 'active_routine_question_id': activeRoutineQuestionId,
    if (activeRoutineQuestionText != null) 'active_routine_question_text': activeRoutineQuestionText,
    'routine_question_reminders_count': routineQuestionRemindersCount,
    'can_send_routine_reminder': canSendRoutineReminder,
    if (latestCuratorMessageId != null)
      'latest_curator_message_id': latestCuratorMessageId,
    'has_active_referral': hasActiveReferral,
    'referral_status': referralStatus.toJson(),
    'is_neo_reassessment': isNeoReassessment,
    if (reassessmentStatus != null) 'reassessment_status': reassessmentStatus,
    if (activeCycleStatus != null) 'active_cycle_status': activeCycleStatus,
    if (previousCycleId != null) 'previous_cycle_id': previousCycleId,
    'is_m1_in_flight': isM1InFlight,
    if (preparatoryAnamnesisVersion != null)
      'preparatory_anamnesis_version': preparatoryAnamnesisVersion,
    if (preparatoryAnamnesisPayloadHash != null)
      'preparatory_anamnesis_payload_hash': preparatoryAnamnesisPayloadHash,
    if (inFlightM1PayloadHash != null)
      'in_flight_m1_payload_hash': inFlightM1PayloadHash,
    if (m1LeaseExpiresAtUtc != null)
      'm1_lease_expires_at_utc': m1LeaseExpiresAtUtc,
    'is_ecg_in_flight': isEcgInFlight,
    if (preparatoryEcgVersion != null)
      'preparatory_ecg_version': preparatoryEcgVersion,
    if (preparatoryEcgReportId != null)
      'preparatory_ecg_report_id': preparatoryEcgReportId,
    if (preparatoryEcgImageHash != null)
      'preparatory_ecg_image_hash': preparatoryEcgImageHash,
    if (preparatoryEcgIdempotencyKey != null)
      'preparatory_ecg_idempotency_key': preparatoryEcgIdempotencyKey,
    if (inFlightEcgImageHash != null)
      'in_flight_ecg_image_hash': inFlightEcgImageHash,
    if (inFlightEcgIdempotencyKey != null)
      'in_flight_ecg_idempotency_key': inFlightEcgIdempotencyKey,
    if (ecgLeaseExpiresAtUtc != null)
      'ecg_lease_expires_at_utc': ecgLeaseExpiresAtUtc,
    'is_lab_ocr_in_flight': isLabOcrInFlight,
    if (preparatoryLabsVersion != null)
      'preparatory_labs_version': preparatoryLabsVersion,
    if (preparatoryLabsReportId != null)
      'preparatory_labs_report_id': preparatoryLabsReportId,
    if (preparatoryLabsOperationId != null)
      'preparatory_labs_operation_id': preparatoryLabsOperationId,
    if (preparatoryLabsDocumentFingerprint != null)
      'preparatory_labs_document_fingerprint':
          preparatoryLabsDocumentFingerprint,
    if (preparatoryLabsIdempotencyKey != null)
      'preparatory_labs_idempotency_key': preparatoryLabsIdempotencyKey,
    if (inFlightLabOcrOperationId != null)
      'in_flight_lab_ocr_operation_id': inFlightLabOcrOperationId,
    if (inFlightLabOcrDocumentFingerprint != null)
      'in_flight_lab_ocr_document_fingerprint':
          inFlightLabOcrDocumentFingerprint,
    if (inFlightLabOcrIdempotencyKey != null)
      'in_flight_lab_ocr_idempotency_key': inFlightLabOcrIdempotencyKey,
    if (labOcrLeaseExpiresAtUtc != null)
      'lab_ocr_lease_expires_at_utc': labOcrLeaseExpiresAtUtc,
    'is_primary_consilium_in_flight': isPrimaryConsiliumInFlight,
    'primary_consilium_status': primaryConsiliumStatus,
    'primary_consilium_stage': primaryConsiliumStage,
    'primary_consilium_completed_specialists':
        primaryConsiliumCompletedSpecialists,
    'primary_consilium_total_specialists': primaryConsiliumTotalSpecialists,
    'primary_consilium_deputy_completed': primaryConsiliumDeputyCompleted,
    'primary_consilium_chief_completed': primaryConsiliumChiefCompleted,
    if (primaryConsiliumFailedStage != null)
      'primary_consilium_failed_stage': primaryConsiliumFailedStage,
    if (primaryConsiliumErrorCode != null)
      'primary_consilium_error_code': primaryConsiliumErrorCode,
    if (primaryConsiliumInFlightIdempotencyKey != null)
      'primary_consilium_in_flight_idempotency_key':
          primaryConsiliumInFlightIdempotencyKey,
    if (primaryConsiliumLastIdempotencyKey != null)
      'primary_consilium_last_idempotency_key':
          primaryConsiliumLastIdempotencyKey,
    if (primaryConsiliumLeaseExpiresAtUtc != null)
      'primary_consilium_lease_expires_at_utc':
          primaryConsiliumLeaseExpiresAtUtc,
    if (primaryConsiliumUpdatedAtUtc != null)
      'primary_consilium_updated_at_utc': primaryConsiliumUpdatedAtUtc,
  };
}

/// Reference interval for a laboratory marker.
/// Matches backend LabReferenceRange schema.
@immutable
class LabReferenceRange {
  final double? low;
  final double? high;
  final String? textRange;

  const LabReferenceRange({this.low, this.high, this.textRange});

  factory LabReferenceRange.fromJson(Map<String, dynamic> json) {
    return LabReferenceRange(
      low: (json['low'] as num?)?.toDouble(),
      high: (json['high'] as num?)?.toDouble(),
      textRange: (json['text'] ?? json['text_range']) as String?,
    );
  }

  Map<String, dynamic> toJson() => {
    if (low != null) 'low': low,
    if (high != null) 'high': high,
    if (textRange != null) 'text': textRange,
    if (textRange != null) 'text_range': textRange,
  };

  /// Strict Backend API payload matching `LabReferenceRange` (`extra="forbid"`).
  Map<String, dynamic> toApiJson() => {
    if (low != null) 'low': low,
    if (high != null) 'high': high,
    if (textRange != null) 'text': textRange,
  };
}

/// Canonical server-defined laboratory clinical category descriptor.
/// Matches backend `LabCategoryDescriptor` schema.
@immutable
class LabCategoryDescriptor {
  final String categoryId;
  final String displayName;

  const LabCategoryDescriptor({
    required this.categoryId,
    required this.displayName,
  });

  /// Canonical 10-category closed set matching backend `LAB_CATEGORY_ORDER`.
  static const List<LabCategoryDescriptor> canonicalDefaults = <LabCategoryDescriptor>[
    LabCategoryDescriptor(categoryId: 'cbc', displayName: 'Complete Blood Count'),
    LabCategoryDescriptor(categoryId: 'biochemistry', displayName: 'Biochemistry & Metabolic'),
    LabCategoryDescriptor(categoryId: 'lipids', displayName: 'Lipid Profile'),
    LabCategoryDescriptor(
      categoryId: 'electrolytes_vitamins',
      displayName: 'Electrolytes, Iron & Vitamins',
    ),
    LabCategoryDescriptor(categoryId: 'hormones', displayName: 'Hormones & Endocrine'),
    LabCategoryDescriptor(
      categoryId: 'inflammation_immune',
      displayName: 'Inflammation & Immunology',
    ),
    LabCategoryDescriptor(categoryId: 'coagulation', displayName: 'Coagulation'),
    LabCategoryDescriptor(categoryId: 'infections', displayName: 'Infections & Microbiology'),
    LabCategoryDescriptor(categoryId: 'urinalysis_stool', displayName: 'Urinalysis & Stool'),
    LabCategoryDescriptor(categoryId: 'other', displayName: 'Other & Specialized'),
  ];

  factory LabCategoryDescriptor.fromJson(Map<String, dynamic> json) {
    final id = (json['category_id'] as String? ?? 'other').trim();
    final name = (json['display_name'] as String? ?? '').trim();
    return LabCategoryDescriptor(
      categoryId: id.isEmpty ? 'other' : id,
      displayName: name.isEmpty ? id : name,
    );
  }

  Map<String, dynamic> toJson() => {
    'category_id': categoryId,
    'display_name': displayName,
  };
}

/// Single immutable observation record in the laboratory ledger.
/// Matches backend LabObservationEntry schema.
@immutable
class LabObservationEntry {
  final String observationId;
  final String markerKey;
  final String displayName;
  final dynamic value;
  final double? numericValue;
  final String? unit;
  final String? sampleDate;
  final LabReferenceRange? referenceRange;
  final String eventType;
  final String? supersedesObservationId;
  final String? supersededByObservationId;
  final String? correctionReason;
  final bool isActive;
  final bool isCriticalFlag;
  final bool isUncertain;
  final String? uncertaintyNote;
  final bool isRecognitionAmbiguous;
  final String recordedAt;
  final String? studyId;
  final bool isUserCorrected;
  final String categoryId;

  const LabObservationEntry({
    required this.observationId,
    required this.markerKey,
    required this.displayName,
    this.value,
    this.numericValue,
    this.unit,
    this.sampleDate,
    this.referenceRange,
    this.eventType = 'initial',
    this.supersedesObservationId,
    this.supersededByObservationId,
    this.correctionReason,
    this.isActive = true,
    this.isCriticalFlag = false,
    this.isUncertain = false,
    this.uncertaintyNote,
    this.isRecognitionAmbiguous = false,
    required this.recordedAt,
    this.studyId,
    this.isUserCorrected = false,
    this.categoryId = 'other',
  });

  factory LabObservationEntry.fromJson(Map<String, dynamic> json) {
    final rawCat = (json['category_id'] as String?)?.trim();
    return LabObservationEntry(
      observationId: json['observation_id'] as String? ?? '',
      markerKey: json['marker_key'] as String? ?? '',
      displayName: json['display_name'] as String? ?? '',
      value: json['value'],
      numericValue: (json['numeric_value'] as num?)?.toDouble(),
      unit: json['unit'] as String?,
      sampleDate: json['sample_date'] as String?,
      referenceRange: json['reference_range'] != null
          ? LabReferenceRange.fromJson(
              Map<String, dynamic>.from(json['reference_range'] as Map),
            )
          : null,
      eventType: json['event_type'] as String? ?? 'initial',
      supersedesObservationId: json['supersedes_observation_id'] as String?,
      supersededByObservationId: json['superseded_by_observation_id'] as String?,
      correctionReason: json['correction_reason'] as String?,
      isActive: json['is_active'] != false,
      isCriticalFlag: json['is_critical_flag'] == true,
      isUncertain: json['is_uncertain'] == true,
      uncertaintyNote: json['uncertainty_note'] as String?,
      isRecognitionAmbiguous: json['is_recognition_ambiguous'] == true,
      recordedAt: json['recorded_at'] as String? ?? '',
      studyId: json['study_id'] as String?,
      isUserCorrected: json['is_user_corrected'] == true,
      categoryId: (rawCat != null && rawCat.isNotEmpty) ? rawCat : 'other',
    );
  }

  Map<String, dynamic> toJson() => {
    'observation_id': observationId,
    'marker_key': markerKey,
    'display_name': displayName,
    if (value != null) 'value': value,
    if (numericValue != null) 'numeric_value': numericValue,
    if (unit != null) 'unit': unit,
    if (sampleDate != null) 'sample_date': sampleDate,
    if (referenceRange != null) 'reference_range': referenceRange!.toJson(),
    'event_type': eventType,
    if (supersedesObservationId != null)
      'supersedes_observation_id': supersedesObservationId,
    if (supersededByObservationId != null)
      'superseded_by_observation_id': supersededByObservationId,
    if (correctionReason != null) 'correction_reason': correctionReason,
    'is_active': isActive,
    'is_critical_flag': isCriticalFlag,
    'is_uncertain': isUncertain,
    if (uncertaintyNote != null) 'uncertainty_note': uncertaintyNote,
    'is_recognition_ambiguous': isRecognitionAmbiguous,
    'recorded_at': recordedAt,
    if (studyId != null) 'study_id': studyId,
    'is_user_corrected': isUserCorrected,
    'category_id': categoryId,
  };
}

/// Per-document / per-page summary returned by Lab Vision OCR intake and recovery endpoints.
/// Matches backend `LabDocumentStatusSummary` schema. Never contains raw file paths or raw filenames.
@immutable
class LabDocumentStatusSummary {
  final String documentId;
  final String fileSha256;
  final String? documentFingerprint;
  final String mimeType;
  final String status;
  final bool hasError;
  final String? errorMessage;
  final int extractedMarkersCount;
  final int confirmedMarkersCount;
  final int requiresVerificationCount;
  final bool isDuplicate;
  final String? duplicateOfDocumentId;
  final String? ocrReportId;
  final String? operationId;

  const LabDocumentStatusSummary({
    required this.documentId,
    required this.fileSha256,
    this.documentFingerprint,
    this.mimeType = 'image/jpeg',
    required this.status,
    this.hasError = false,
    this.errorMessage,
    this.extractedMarkersCount = 0,
    this.confirmedMarkersCount = 0,
    this.requiresVerificationCount = 0,
    this.isDuplicate = false,
    this.duplicateOfDocumentId,
    this.ocrReportId,
    this.operationId,
  });

  factory LabDocumentStatusSummary.fromJson(Map<String, dynamic> json) {
    return LabDocumentStatusSummary(
      documentId: json['document_id']?.toString() ?? '',
      fileSha256: json['file_sha256']?.toString() ?? '',
      documentFingerprint: json['document_fingerprint']?.toString(),
      mimeType: json['mime_type']?.toString() ?? 'image/jpeg',
      status: json['status']?.toString() ?? 'processed',
      hasError: json['has_error'] == true ||
          (json['status']?.toString().toLowerCase() == 'error'),
      errorMessage: json['error_message']?.toString(),
      extractedMarkersCount:
          (json['extracted_markers_count'] as num?)?.toInt() ?? 0,
      confirmedMarkersCount:
          (json['confirmed_markers_count'] as num?)?.toInt() ?? 0,
      requiresVerificationCount:
          (json['requires_verification_count'] as num?)?.toInt() ?? 0,
      isDuplicate: json['is_duplicate'] == true,
      duplicateOfDocumentId: json['duplicate_of_document_id']?.toString(),
      ocrReportId: json['ocr_report_id']?.toString(),
      operationId: json['operation_id']?.toString(),
    );
  }

  Map<String, dynamic> toJson() => {
    'document_id': documentId,
    'file_sha256': fileSha256,
    if (documentFingerprint != null) 'document_fingerprint': documentFingerprint,
    'mime_type': mimeType,
    'status': status,
    'has_error': hasError,
    if (errorMessage != null) 'error_message': errorMessage,
    'extracted_markers_count': extractedMarkersCount,
    'confirmed_markers_count': confirmedMarkersCount,
    'requires_verification_count': requiresVerificationCount,
    'is_duplicate': isDuplicate,
    if (duplicateOfDocumentId != null)
      'duplicate_of_document_id': duplicateOfDocumentId,
    if (ocrReportId != null) 'ocr_report_id': ocrReportId,
    if (operationId != null) 'operation_id': operationId,
  };
}

/// Authoritative laboratory ledger state and unreviewed changes indicator.
/// Matches backend LabLedgerStateResponse schema (including C2-D3.2 operation-level recovery).
@immutable
class LabLedgerStateResponse {
  final String cycleId;
  final String? patientId;
  final int ledgerVersion;
  final int lastEvaluatedLedgerVersion;
  final bool hasUnreviewedLabChanges;
  final String evaluationStatus;
  final String evaluationNotice;
  final bool hasCriticalFlags;
  final String safetyNotice;
  final Map<String, LabObservationEntry> activeMarkers;
  final List<LabObservationEntry> observationsHistory;
  final bool isLabOcrInFlight;
  final String? inFlightLabOcrOperationId;
  final String? inFlightLabOcrDocumentFingerprint;
  final String? inFlightLabOcrIdempotencyKey;
  final String? labOcrLeaseExpiresAtUtc;
  final String? latestOcrOperationId;
  final String? latestOcrReportId;
  final String? latestOcrDocumentFingerprint;
  final String? latestOcrOperationSignature;
  final String? latestOcrIdempotencyKey;
  final String? latestOcrStatus;
  final bool latestOcrHasPartialErrors;
  final int latestOcrExtractedCount;
  final int latestOcrConfirmedCount;
  final int latestOcrRequiresVerificationCount;
  final VisionOcrDocumentMetadata? latestOcrDocumentMetadata;
  final List<VisionOcrMarkerItem> latestOcrConfirmedMarkers;
  final List<VisionOcrMarkerItem> latestOcrUnconfirmedMarkers;
  final List<VisionOcrMarkerItem> latestOcrMarkers;
  final bool matchedOcrOperationFound;
  final List<LabDocumentStatusSummary> documents;
  final List<LabCategoryDescriptor> categoryCatalog;

  const LabLedgerStateResponse({
    required this.cycleId,
    this.patientId,
    required this.ledgerVersion,
    required this.lastEvaluatedLedgerVersion,
    required this.hasUnreviewedLabChanges,
    required this.evaluationStatus,
    required this.evaluationNotice,
    this.hasCriticalFlags = false,
    required this.safetyNotice,
    this.activeMarkers = const {},
    this.observationsHistory = const [],
    this.isLabOcrInFlight = false,
    this.inFlightLabOcrOperationId,
    this.inFlightLabOcrDocumentFingerprint,
    this.inFlightLabOcrIdempotencyKey,
    this.labOcrLeaseExpiresAtUtc,
    this.latestOcrOperationId,
    this.latestOcrReportId,
    this.latestOcrDocumentFingerprint,
    this.latestOcrOperationSignature,
    this.latestOcrIdempotencyKey,
    this.latestOcrStatus,
    this.latestOcrHasPartialErrors = false,
    this.latestOcrExtractedCount = 0,
    this.latestOcrConfirmedCount = 0,
    this.latestOcrRequiresVerificationCount = 0,
    this.latestOcrDocumentMetadata,
    this.latestOcrConfirmedMarkers = const [],
    this.latestOcrUnconfirmedMarkers = const [],
    this.latestOcrMarkers = const [],
    this.matchedOcrOperationFound = false,
    this.documents = const [],
    this.categoryCatalog = LabCategoryDescriptor.canonicalDefaults,
  });

  factory LabLedgerStateResponse.fromJson(Map<String, dynamic> json) {
    final activeMap = <String, LabObservationEntry>{};
    if (json['active_markers'] is Map) {
      (json['active_markers'] as Map).forEach((k, v) {
        if (v is Map) {
          activeMap[k.toString()] =
              LabObservationEntry.fromJson(Map<String, dynamic>.from(v));
        }
      });
    }

    final historyList = <LabObservationEntry>[];
    if (json['observations_history'] is List) {
      for (final item in json['observations_history'] as List) {
        if (item is Map) {
          historyList.add(
            LabObservationEntry.fromJson(Map<String, dynamic>.from(item)),
          );
        }
      }
    }

    List<VisionOcrMarkerItem> parseMarkerList(dynamic raw) {
      if (raw is! List) return const [];
      return raw
          .whereType<Map>()
          .map((m) => VisionOcrMarkerItem.fromJson(Map<String, dynamic>.from(m)))
          .toList();
    }

    final docsList = <LabDocumentStatusSummary>[];
    if (json['documents'] is List) {
      for (final item in json['documents'] as List) {
        if (item is Map) {
          docsList.add(
            LabDocumentStatusSummary.fromJson(Map<String, dynamic>.from(item)),
          );
        }
      }
    }

    final catalogList = <LabCategoryDescriptor>[];
    if (json['category_catalog'] is List) {
      for (final item in json['category_catalog'] as List) {
        if (item is Map) {
          catalogList.add(
            LabCategoryDescriptor.fromJson(Map<String, dynamic>.from(item)),
          );
        }
      }
    }

    final confirmedOcr = parseMarkerList(json['latest_ocr_confirmed_markers']);
    final unconfirmedOcr = parseMarkerList(json['latest_ocr_unconfirmed_markers']);
    final allOcrMarkers = parseMarkerList(json['latest_ocr_markers']);

    return LabLedgerStateResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      patientId: json['patient_id'] as String?,
      ledgerVersion: (json['ledger_version'] as num?)?.toInt() ?? 0,
      lastEvaluatedLedgerVersion:
          (json['last_evaluated_ledger_version'] as num?)?.toInt() ?? 0,
      hasUnreviewedLabChanges: json['has_unreviewed_lab_changes'] == true,
      evaluationStatus: json['evaluation_status'] as String? ?? '',
      evaluationNotice: json['evaluation_notice'] as String? ?? '',
      hasCriticalFlags: json['has_critical_flags'] == true,
      safetyNotice: json['safety_notice'] as String? ?? '',
      activeMarkers: activeMap,
      observationsHistory: historyList,
      isLabOcrInFlight: json['is_lab_ocr_in_flight'] == true,
      inFlightLabOcrOperationId:
          json['in_flight_lab_ocr_operation_id'] as String?,
      inFlightLabOcrDocumentFingerprint:
          json['in_flight_lab_ocr_document_fingerprint'] as String?,
      inFlightLabOcrIdempotencyKey:
          json['in_flight_lab_ocr_idempotency_key'] as String?,
      labOcrLeaseExpiresAtUtc: json['lab_ocr_lease_expires_at_utc'] as String?,
      latestOcrOperationId: json['latest_ocr_operation_id'] as String?,
      latestOcrReportId: json['latest_ocr_report_id'] as String?,
      latestOcrDocumentFingerprint:
          json['latest_ocr_document_fingerprint'] as String?,
      latestOcrOperationSignature:
          json['latest_ocr_operation_signature'] as String?,
      latestOcrIdempotencyKey: json['latest_ocr_idempotency_key'] as String?,
      latestOcrStatus: json['latest_ocr_status'] as String?,
      latestOcrHasPartialErrors: json['latest_ocr_has_partial_errors'] == true,
      latestOcrExtractedCount:
          (json['latest_ocr_extracted_count'] as num?)?.toInt() ??
              allOcrMarkers.length,
      latestOcrConfirmedCount:
          (json['latest_ocr_confirmed_count'] as num?)?.toInt() ??
              confirmedOcr.length,
      latestOcrRequiresVerificationCount:
          (json['latest_ocr_requires_verification_count'] as num?)?.toInt() ??
              unconfirmedOcr.length,
      latestOcrDocumentMetadata: json['latest_ocr_document_metadata'] is Map
          ? VisionOcrDocumentMetadata.fromJson(
              Map<String, dynamic>.from(
                json['latest_ocr_document_metadata'] as Map,
              ),
            )
          : null,
      latestOcrConfirmedMarkers: confirmedOcr,
      latestOcrUnconfirmedMarkers: unconfirmedOcr,
      latestOcrMarkers: allOcrMarkers,
      matchedOcrOperationFound: json['matched_ocr_operation_found'] == true,
      documents: docsList,
      categoryCatalog: catalogList.isNotEmpty
          ? catalogList
          : LabCategoryDescriptor.canonicalDefaults,
    );
  }

  Map<String, dynamic> toJson() => {
    'cycle_id': cycleId,
    if (patientId != null) 'patient_id': patientId,
    'ledger_version': ledgerVersion,
    'last_evaluated_ledger_version': lastEvaluatedLedgerVersion,
    'has_unreviewed_lab_changes': hasUnreviewedLabChanges,
    'evaluation_status': evaluationStatus,
    'evaluation_notice': evaluationNotice,
    'has_critical_flags': hasCriticalFlags,
    'safety_notice': safetyNotice,
    'active_markers': activeMarkers.map((k, v) => MapEntry(k, v.toJson())),
    'observations_history': observationsHistory.map((v) => v.toJson()).toList(),
    'is_lab_ocr_in_flight': isLabOcrInFlight,
    if (inFlightLabOcrOperationId != null)
      'in_flight_lab_ocr_operation_id': inFlightLabOcrOperationId,
    if (inFlightLabOcrDocumentFingerprint != null)
      'in_flight_lab_ocr_document_fingerprint':
          inFlightLabOcrDocumentFingerprint,
    if (inFlightLabOcrIdempotencyKey != null)
      'in_flight_lab_ocr_idempotency_key': inFlightLabOcrIdempotencyKey,
    if (labOcrLeaseExpiresAtUtc != null)
      'lab_ocr_lease_expires_at_utc': labOcrLeaseExpiresAtUtc,
    if (latestOcrOperationId != null)
      'latest_ocr_operation_id': latestOcrOperationId,
    if (latestOcrReportId != null) 'latest_ocr_report_id': latestOcrReportId,
    if (latestOcrDocumentFingerprint != null)
      'latest_ocr_document_fingerprint': latestOcrDocumentFingerprint,
    if (latestOcrOperationSignature != null)
      'latest_ocr_operation_signature': latestOcrOperationSignature,
    if (latestOcrIdempotencyKey != null)
      'latest_ocr_idempotency_key': latestOcrIdempotencyKey,
    if (latestOcrStatus != null) 'latest_ocr_status': latestOcrStatus,
    'latest_ocr_has_partial_errors': latestOcrHasPartialErrors,
    'latest_ocr_extracted_count': latestOcrExtractedCount,
    'latest_ocr_confirmed_count': latestOcrConfirmedCount,
    'latest_ocr_requires_verification_count': latestOcrRequiresVerificationCount,
    if (latestOcrDocumentMetadata != null)
      'latest_ocr_document_metadata': latestOcrDocumentMetadata!.toJson(),
    'latest_ocr_confirmed_markers':
        latestOcrConfirmedMarkers.map((m) => m.toJson()).toList(),
    'latest_ocr_unconfirmed_markers':
        latestOcrUnconfirmedMarkers.map((m) => m.toJson()).toList(),
    'latest_ocr_markers': latestOcrMarkers.map((m) => m.toJson()).toList(),
    'matched_ocr_operation_found': matchedOcrOperationFound,
    'documents': documents.map((d) => d.toJson()).toList(),
    'category_catalog': categoryCatalog.map((c) => c.toJson()).toList(),
  };
}

/// Numeric vitals thresholds derived from Chief Physician consilium evaluation.
/// Matches backend ClientVitalsThresholds schema.
@immutable
class ClientVitalsThresholds {
  final int minPessimumBpm;
  final int maxPessimumBpm;
  final int maxSpikeDeltaBpm;

  const ClientVitalsThresholds({
    required this.minPessimumBpm,
    required this.maxPessimumBpm,
    required this.maxSpikeDeltaBpm,
  });

  factory ClientVitalsThresholds.fromJson(Map<String, dynamic> json) {
    return ClientVitalsThresholds(
      minPessimumBpm: json['min_pessimum_bpm'] as int? ?? 45,
      maxPessimumBpm: json['max_pessimum_bpm'] as int? ?? 115,
      maxSpikeDeltaBpm: json['max_spike_delta_bpm'] as int? ?? 25,
    );
  }

  Map<String, dynamic> toJson() => {
    'min_pessimum_bpm': minPessimumBpm,
    'max_pessimum_bpm': maxPessimumBpm,
    'max_spike_delta_bpm': maxSpikeDeltaBpm,
  };
}

/// Dated organ entry for client silhouette visualization.
/// Matches backend ClientDatedSystemEntry schema.
@immutable
class ClientDatedSystemEntry {
  final String date;
  final String summary;
  final bool hasChanges;

  const ClientDatedSystemEntry({
    required this.date,
    required this.summary,
    this.hasChanges = true,
  });

  factory ClientDatedSystemEntry.fromJson(Map<String, dynamic> json) {
    return ClientDatedSystemEntry(
      date: json['date'] as String? ?? '',
      summary: json['summary'] as String? ?? '',
      hasChanges: json['has_changes'] != false,
    );
  }

  Map<String, dynamic> toJson() => {
    'date': date,
    'summary': summary,
    'has_changes': hasChanges,
  };
}

/// Client-facing user report content.
/// Matches backend ClientReportContent schema (strictly forbids internal fields).
@immutable
class ClientReportContent {
  final String title;
  final String summary;
  final String? reportDate;
  final String? systemKey;
  final String? dashboardSystemId;
  final String? systemStatus;
  final bool? hasChanges;
  final List<String> highlights;
  final Map<String, dynamic> metrics;
  final List<ClientDatedSystemEntry> entries;

  const ClientReportContent({
    this.title = 'Aegis Wellness Summary',
    required this.summary,
    this.reportDate,
    this.systemKey,
    this.dashboardSystemId,
    this.systemStatus,
    this.hasChanges,
    this.highlights = const [],
    this.metrics = const {},
    this.entries = const [],
  });

  factory ClientReportContent.fromJson(Map<String, dynamic> json) {
    final highlightsList = (json['highlights'] as List<dynamic>? ?? [])
        .map((e) => e.toString())
        .toList();
    final metricsMap = json['metrics'] is Map
        ? Map<String, dynamic>.from(json['metrics'] as Map)
        : <String, dynamic>{};
    final entriesList = (json['entries'] as List<dynamic>? ?? [])
        .whereType<Map>()
        .map((e) => ClientDatedSystemEntry.fromJson(Map<String, dynamic>.from(e)))
        .toList();

    return ClientReportContent(
      title: json['title'] as String? ?? 'Aegis Wellness Summary',
      summary: json['summary'] as String? ?? '',
      reportDate: json['report_date'] as String?,
      systemKey: json['system_key'] as String?,
      dashboardSystemId: json['dashboard_system_id'] as String?,
      systemStatus: json['system_status'] as String?,
      hasChanges: json['has_changes'] as bool?,
      highlights: highlightsList,
      metrics: metricsMap,
      entries: entriesList,
    );
  }

  Map<String, dynamic> toJson() => {
    'title': title,
    'summary': summary,
    if (reportDate != null) 'report_date': reportDate,
    if (systemKey != null) 'system_key': systemKey,
    if (dashboardSystemId != null) 'dashboard_system_id': dashboardSystemId,
    if (systemStatus != null) 'system_status': systemStatus,
    if (hasChanges != null) 'has_changes': hasChanges,
    'highlights': highlights,
    'metrics': metrics,
    'entries': entries.map((e) => e.toJson()).toList(),
  };
}

/// Client-safe model report representation.
/// Matches backend ClientModelReportResponse schema.
@immutable
class ClientModelReportResponse {
  final String reportId;
  final String cycleId;
  final String? sprintId;
  final String? sessionId;
  final String model;
  final String reportType;
  final String privacyLevel;
  final int version;
  final ClientReportContent content;
  final DateTime createdAt;

  const ClientModelReportResponse({
    required this.reportId,
    required this.cycleId,
    this.sprintId,
    this.sessionId,
    required this.model,
    required this.reportType,
    this.privacyLevel = 'client_facing',
    required this.version,
    required this.content,
    required this.createdAt,
  });

  factory ClientModelReportResponse.fromJson(Map<String, dynamic> json) {
    final privacy = json['privacy_level'] as String? ?? 'client_facing';
    if (privacy != 'client_facing') {
      throw FormatException(
        'Security Violation: Received report with non-client_facing privacy_level ($privacy)',
      );
    }
    return ClientModelReportResponse(
      reportId: json['report_id'] as String? ?? '',
      cycleId: json['cycle_id'] as String? ?? '',
      sprintId: json['sprint_id'] as String?,
      sessionId: json['session_id'] as String?,
      model: json['model'] as String? ?? '',
      reportType: json['report_type'] as String? ?? '',
      privacyLevel: privacy,
      version: json['version'] as int? ?? 1,
      content: ClientReportContent.fromJson(
        Map<String, dynamic>.from(json['content'] as Map? ?? {}),
      ),
      createdAt: DateTime.tryParse(json['created_at'] as String? ?? '')?.toUtc() ??
          DateTime.now().toUtc(),
    );
  }

  Map<String, dynamic> toJson() => {
    'report_id': reportId,
    'cycle_id': cycleId,
    if (sprintId != null) 'sprint_id': sprintId,
    if (sessionId != null) 'session_id': sessionId,
    'model': model,
    'report_type': reportType,
    'privacy_level': privacyLevel,
    'version': version,
    'content': content.toJson(),
    'created_at': createdAt.toUtc().toIso8601String(),
  };
}

/// Result returned from Primary Consilium execution or recovery.
/// Matches backend PrimaryConsiliumClientResponse schema.
@immutable
class PrimaryConsiliumClientResponse {
  final String cycleId;
  final String reportDate;
  final ClientModelReportResponse overallReport;
  final Map<String, ClientModelReportResponse> systemReports;
  final ClientVitalsThresholds vitalsThresholds;
  final String mode;

  bool get isNeoReassessment => mode == 'neo_reassessment';

  const PrimaryConsiliumClientResponse({
    required this.cycleId,
    required this.reportDate,
    required this.overallReport,
    this.systemReports = const {},
    required this.vitalsThresholds,
    this.mode = 'initial',
  });

  factory PrimaryConsiliumClientResponse.fromJson(Map<String, dynamic> json) {
    final sysReports = <String, ClientModelReportResponse>{};
    if (json['system_reports'] is Map) {
      (json['system_reports'] as Map).forEach((k, v) {
        if (v is Map) {
          sysReports[k.toString()] =
              ClientModelReportResponse.fromJson(Map<String, dynamic>.from(v));
        }
      });
    }

    return PrimaryConsiliumClientResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      reportDate: json['report_date'] as String? ?? '',
      overallReport: ClientModelReportResponse.fromJson(
        Map<String, dynamic>.from(json['overall_report'] as Map? ?? {}),
      ),
      systemReports: sysReports,
      vitalsThresholds: ClientVitalsThresholds.fromJson(
        Map<String, dynamic>.from(json['vitals_thresholds'] as Map? ?? {}),
      ),
      mode: json['mode'] as String? ?? 'initial',
    );
  }

  Map<String, dynamic> toJson() => {
    'cycle_id': cycleId,
    'report_date': reportDate,
    'overall_report': overallReport.toJson(),
    'system_reports': systemReports.map((k, v) => MapEntry(k, v.toJson())),
    'vitals_thresholds': vitalsThresholds.toJson(),
    'mode': mode,
  };
}

/// Matches backend WeeklyConsiliumClientResponse schema.
@immutable
class WeeklyConsiliumClientResponse {
  final String cycleId;
  final String sprintId;
  final int sprintNumber;
  final String reportDate;
  final ClientModelReportResponse overallReport;
  final Map<String, ClientModelReportResponse> systemReports;

  const WeeklyConsiliumClientResponse({
    required this.cycleId,
    required this.sprintId,
    required this.sprintNumber,
    required this.reportDate,
    required this.overallReport,
    this.systemReports = const {},
  });

  factory WeeklyConsiliumClientResponse.fromJson(Map<String, dynamic> json) {
    final sysReports = <String, ClientModelReportResponse>{};
    if (json['system_reports'] is Map) {
      (json['system_reports'] as Map).forEach((k, v) {
        if (v is Map) {
          sysReports[k.toString()] =
              ClientModelReportResponse.fromJson(Map<String, dynamic>.from(v));
        }
      });
    }

    return WeeklyConsiliumClientResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      sprintId: json['sprint_id'] as String? ?? '',
      sprintNumber: json['sprint_number'] as int? ?? 1,
      reportDate: json['report_date'] as String? ?? '',
      overallReport: ClientModelReportResponse.fromJson(
        Map<String, dynamic>.from(json['overall_report'] as Map? ?? {}),
      ),
      systemReports: sysReports,
    );
  }

  Map<String, dynamic> toJson() => {
    'cycle_id': cycleId,
    'sprint_id': sprintId,
    'sprint_number': sprintNumber,
    'report_date': reportDate,
    'overall_report': overallReport.toJson(),
    'system_reports': systemReports.map((k, v) => MapEntry(k, v.toJson())),
  };
}

/// Pulse spike context for Athena curator Mode 2 intervention.
/// Matches backend AthenaVitalsAlertContext schema.
@immutable
class AthenaVitalsAlertContext {
  final int currentPulse;
  final int baselinePulse;
  final String? measuredAt;
  final String? notes;

  const AthenaVitalsAlertContext({
    required this.currentPulse,
    required this.baselinePulse,
    this.measuredAt,
    this.notes,
  });

  factory AthenaVitalsAlertContext.fromJson(Map<String, dynamic> json) {
    return AthenaVitalsAlertContext(
      currentPulse: json['current_pulse'] as int? ?? 0,
      baselinePulse: json['baseline_pulse'] as int? ?? 0,
      measuredAt: json['measured_at'] as String?,
      notes: json['notes'] as String?,
    );
  }

  Map<String, dynamic> toJson() => {
    'current_pulse': currentPulse,
    'baseline_pulse': baselinePulse,
    if (measuredAt != null) 'measured_at': measuredAt,
    if (notes != null) 'notes': notes,
  };
}

/// Request payload for Athena conversational turn.
/// Matches backend AthenaChatRequest schema (forbids foreign patient/cycle overrides).
/// Strictly requires a stable, non-empty [idempotencyKey] for every logical turn to ensure
/// deterministic replay protection across network retries, timeouts, and auth refreshes.
@immutable
class AthenaChatRequest {
  final String? message;
  final String eventType;
  final AthenaVitalsAlertContext? vitalsAlert;
  final int? sprintDay;
  final int? sprintNumber;
  final String idempotencyKey;
  final String? chatId;
  final String? episodeId;
  final String? triggerKind;
  final String? timezone;
  final String? questionId;
  final String? goalId;

  const AthenaChatRequest({
    this.message,
    this.eventType = 'user_message',
    this.vitalsAlert,
    this.sprintDay,
    this.sprintNumber,
    required this.idempotencyKey,
    this.chatId,
    this.episodeId,
    this.triggerKind,
    this.timezone,
    this.questionId,
    this.goalId,
  }) : assert(idempotencyKey.length > 0, 'idempotencyKey must be non-empty');

  /// Creates a new logical chat turn with an explicitly minted or supplied [idempotencyKey].
  /// If omitted, generates a cryptographically random RFC 4122 compliant UUID v4 string.
  factory AthenaChatRequest.createTurn({
    String? message,
    String eventType = 'user_message',
    AthenaVitalsAlertContext? vitalsAlert,
    int? sprintDay,
    int? sprintNumber,
    String? idempotencyKey,
    String? chatId,
    String? episodeId,
    String? triggerKind,
    String? timezone,
    String? questionId,
    String? goalId,
  }) {
    return AthenaChatRequest(
      message: message,
      eventType: eventType,
      vitalsAlert: vitalsAlert,
      sprintDay: sprintDay,
      sprintNumber: sprintNumber,
      idempotencyKey: idempotencyKey ?? generateUuidV4(),
      chatId: chatId,
      episodeId: episodeId,
      triggerKind: triggerKind,
      timezone: timezone,
      questionId: questionId,
      goalId: goalId,
    );
  }

  static final Random _secureRandom = Random.secure();

  /// Generates a cryptographically random RFC 4122 compliant UUID v4 string (36 chars).
  /// Contains zero patient identifiers, zero medical context, and does not depend on system time.
  static String generateUuidV4() {
    final bytes = List<int>.generate(16, (_) => _secureRandom.nextInt(256));
    bytes[6] = (bytes[6] & 0x0f) | 0x40; // Version 4
    bytes[8] = (bytes[8] & 0x3f) | 0x80; // Variant 10xx
    final hex = bytes.map((b) => b.toRadixString(16).padLeft(2, '0')).toList();
    return '${hex[0]}${hex[1]}${hex[2]}${hex[3]}-'
        '${hex[4]}${hex[5]}-'
        '${hex[6]}${hex[7]}-'
        '${hex[8]}${hex[9]}-'
        '${hex[10]}${hex[11]}${hex[12]}${hex[13]}${hex[14]}${hex[15]}';
  }

  /// Validates whether [value] is a valid RFC 4122 UUID v4 string.
  static bool isValidUuidV4(String? value) {
    if (value == null) return false;
    final uuidRegex = RegExp(
      r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',
      caseSensitive: false,
    );
    return uuidRegex.hasMatch(value.trim());
  }

  AthenaChatRequest copyWith({
    String? message,
    String? eventType,
    AthenaVitalsAlertContext? vitalsAlert,
    int? sprintDay,
    int? sprintNumber,
    String? idempotencyKey,
    String? chatId,
    String? episodeId,
    String? triggerKind,
    String? timezone,
    String? questionId,
    String? goalId,
  }) {
    return AthenaChatRequest(
      message: message ?? this.message,
      eventType: eventType ?? this.eventType,
      vitalsAlert: vitalsAlert ?? this.vitalsAlert,
      sprintDay: sprintDay ?? this.sprintDay,
      sprintNumber: sprintNumber ?? this.sprintNumber,
      idempotencyKey: idempotencyKey ?? this.idempotencyKey,
      chatId: chatId ?? this.chatId,
      episodeId: episodeId ?? this.episodeId,
      triggerKind: triggerKind ?? this.triggerKind,
      timezone: timezone ?? this.timezone,
      questionId: questionId ?? this.questionId,
      goalId: goalId ?? this.goalId,
    );
  }

  factory AthenaChatRequest.fromJson(Map<String, dynamic> json) {
    final rawKey = json['idempotency_key'];
    if (rawKey == null || rawKey is! String || rawKey.trim().isEmpty) {
      throw const FormatException(
        'Missing or invalid required "idempotency_key" in AthenaChatRequest payload.',
      );
    }
    return AthenaChatRequest(
      message: json['message'] as String?,
      eventType: json['event_type'] as String? ?? 'user_message',
      vitalsAlert: json['vitals_alert'] != null
          ? AthenaVitalsAlertContext.fromJson(
              Map<String, dynamic>.from(json['vitals_alert'] as Map),
            )
          : null,
      sprintDay: json['sprint_day'] as int?,
      sprintNumber: (json['sprint_number'] as num?)?.toInt(),
      idempotencyKey: rawKey.trim(),
      chatId: json['chat_id'] as String?,
      episodeId: json['episode_id'] as String?,
      triggerKind: json['trigger_kind'] as String?,
      timezone: json['timezone'] as String?,
      questionId: json['question_id'] as String?,
      goalId: json['goal_id'] as String?,
    );
  }

  Map<String, dynamic> toJson() {
    final map = <String, dynamic>{
      'event_type': eventType,
      'idempotency_key': idempotencyKey,
    };
    if (message != null) map['message'] = message;
    if (vitalsAlert != null) map['vitals_alert'] = vitalsAlert!.toJson();
    if (sprintDay != null) map['sprint_day'] = sprintDay;
    if (sprintNumber != null) map['sprint_number'] = sprintNumber;
    if (chatId != null && chatId!.trim().isNotEmpty) {
      map['chat_id'] = chatId!.trim();
    }
    if (episodeId != null && episodeId!.trim().isNotEmpty) {
      map['episode_id'] = episodeId!.trim();
    }
    if (triggerKind != null && triggerKind!.trim().isNotEmpty) {
      map['trigger_kind'] = triggerKind!.trim();
    }
    if (timezone != null && timezone!.trim().isNotEmpty) {
      map['timezone'] = timezone!.trim();
    }
    if (questionId != null && questionId!.trim().isNotEmpty) {
      map['question_id'] = questionId!.trim();
    }
    if (goalId != null && goalId!.trim().isNotEmpty) {
      map['goal_id'] = goalId!.trim();
    }
    return map;
  }
}

/// Server-authoritative Athena chat thread contract (Weekly Chat or Emergency Chat).
/// Matches backend `AthenaChatThreadRecord` schema.
@immutable
class AthenaChatThreadRecord {
  final String chatId;
  final String chatType; // 'weekly' | 'emergency'
  final String title;
  final String cycleId;
  final String? patientId;
  final int? weekNumber;
  final String? episodeId;
  final String status; // 'active' | 'archived_read_only'
  final String createdAtUtc;
  final String? archivedAtUtc;
  final String? lastMessageAtUtc;

  const AthenaChatThreadRecord({
    required this.chatId,
    this.chatType = 'weekly',
    required this.title,
    required this.cycleId,
    this.patientId,
    this.weekNumber,
    this.episodeId,
    this.status = 'active',
    required this.createdAtUtc,
    this.archivedAtUtc,
    this.lastMessageAtUtc,
  });

  bool get isWeekly => chatType.trim().toLowerCase() == 'weekly';
  bool get isEmergency => chatType.trim().toLowerCase() == 'emergency';
  bool get isActive => status.trim().toLowerCase() == 'active';
  bool get isArchivedReadOnly =>
      status.trim().toLowerCase() == 'archived_read_only';

  AthenaChatThreadRecord copyWith({
    String? chatId,
    String? chatType,
    String? title,
    String? cycleId,
    String? patientId,
    int? weekNumber,
    String? episodeId,
    String? status,
    String? createdAtUtc,
    String? archivedAtUtc,
    String? lastMessageAtUtc,
  }) {
    return AthenaChatThreadRecord(
      chatId: chatId ?? this.chatId,
      chatType: chatType ?? this.chatType,
      title: title ?? this.title,
      cycleId: cycleId ?? this.cycleId,
      patientId: patientId ?? this.patientId,
      weekNumber: weekNumber ?? this.weekNumber,
      episodeId: episodeId ?? this.episodeId,
      status: status ?? this.status,
      createdAtUtc: createdAtUtc ?? this.createdAtUtc,
      archivedAtUtc: archivedAtUtc ?? this.archivedAtUtc,
      lastMessageAtUtc: lastMessageAtUtc ?? this.lastMessageAtUtc,
    );
  }

  factory AthenaChatThreadRecord.fromJson(Map<String, dynamic> json) {
    return AthenaChatThreadRecord(
      chatId: json['chat_id'] as String? ?? '',
      chatType: json['chat_type'] as String? ?? 'weekly',
      title: json['title'] as String? ?? '',
      cycleId: json['cycle_id'] as String? ?? '',
      patientId: json['patient_id'] as String?,
      weekNumber: (json['week_number'] as num?)?.toInt(),
      episodeId: json['episode_id'] as String?,
      status: json['status'] as String? ?? 'active',
      createdAtUtc: json['created_at_utc'] as String? ?? '',
      archivedAtUtc: json['archived_at_utc'] as String?,
      lastMessageAtUtc: json['last_message_at_utc'] as String?,
    );
  }

  Map<String, dynamic> toJson() => {
    'chat_id': chatId,
    'chat_type': chatType,
    'title': title,
    'cycle_id': cycleId,
    if (patientId != null) 'patient_id': patientId,
    if (weekNumber != null) 'week_number': weekNumber,
    if (episodeId != null) 'episode_id': episodeId,
    'status': status,
    'created_at_utc': createdAtUtc,
    if (archivedAtUtc != null) 'archived_at_utc': archivedAtUtc,
    if (lastMessageAtUtc != null) 'last_message_at_utc': lastMessageAtUtc,
  };
}

/// Server-authoritative 5-second emergency transition contract.
/// Matches backend `AthenaEmergencyTransitionContract` schema.
@immutable
class AthenaEmergencyTransitionContract {
  final bool emergencyTransitionRequired;
  final String targetChatId;
  final String episodeId;
  final int delaySeconds;
  final String sourceChatId;
  final String transferMessageId;
  final String? userMessageId;
  final String? clinicalLogReportId;
  final String triggerKind;
  final String? transitionReason;
  final String? immediateEmergencyGuidance;

  const AthenaEmergencyTransitionContract({
    this.emergencyTransitionRequired = true,
    required this.targetChatId,
    required this.episodeId,
    this.delaySeconds = 5,
    required this.sourceChatId,
    required this.transferMessageId,
    this.userMessageId,
    this.clinicalLogReportId,
    this.triggerKind = 'conversational_emergency',
    this.transitionReason,
    this.immediateEmergencyGuidance,
  });

  factory AthenaEmergencyTransitionContract.fromJson(
    Map<String, dynamic> json,
  ) {
    return AthenaEmergencyTransitionContract(
      emergencyTransitionRequired:
          json['emergency_transition_required'] != false,
      targetChatId: json['target_chat_id'] as String? ?? '',
      episodeId: json['episode_id'] as String? ?? '',
      delaySeconds: (json['delay_seconds'] as num?)?.toInt() ?? 5,
      sourceChatId: json['source_chat_id'] as String? ?? '',
      transferMessageId: json['transfer_message_id'] as String? ?? '',
      userMessageId: json['user_message_id'] as String?,
      clinicalLogReportId: json['clinical_log_report_id'] as String?,
      triggerKind:
          json['trigger_kind'] as String? ?? 'conversational_emergency',
      transitionReason: json['transition_reason'] as String?,
      immediateEmergencyGuidance:
          json['immediate_emergency_guidance'] as String?,
    );
  }

  Map<String, dynamic> toJson() => {
    'emergency_transition_required': emergencyTransitionRequired,
    'target_chat_id': targetChatId,
    'episode_id': episodeId,
    'delay_seconds': delaySeconds,
    'source_chat_id': sourceChatId,
    'transfer_message_id': transferMessageId,
    if (userMessageId != null) 'user_message_id': userMessageId,
    if (clinicalLogReportId != null)
      'clinical_log_report_id': clinicalLogReportId,
    'trigger_kind': triggerKind,
    if (transitionReason != null) 'transition_reason': transitionReason,
    if (immediateEmergencyGuidance != null)
      'immediate_emergency_guidance': immediateEmergencyGuidance,
  };
}

/// Authoritative server-side daily regular message quota state (`5/day` per local IANA date).
/// Matches backend `AthenaDailyQuotaStatusResponse` schema.
@immutable
class AthenaDailyQuotaStatusResponse {
  final String cycleId;
  final String? patientId;
  final int dailyMessageLimit;
  final int dailyMessagesUsed;
  final int dailyMessagesRemaining;
  final String quotaLocalDate;
  final String quotaTimezone;
  final String quotaResetsAtUtc;
  final int used;
  final int limit;
  final int remaining;
  final String quotaDate;
  final String timezone;
  final String resetsAtUtc;
  final bool quotaExceeded;
  final bool freeFirstAnswerAvailable;
  final bool freeFirstAnswerAvailableToday;
  final bool freeFirstAnswerUsedToday;
  final String? activeFirstQuestionId;
  final String? activeFirstGoalId;
  final String? pendingFirstQuestionId;
  final String? pendingFirstGoalId;
  final String? activeEmergencyChatId;
  final String? activeEpisodeId;
  final bool sosAvailable;

  const AthenaDailyQuotaStatusResponse({
    required this.cycleId,
    this.patientId,
    this.dailyMessageLimit = 5,
    this.dailyMessagesUsed = 0,
    this.dailyMessagesRemaining = 5,
    this.quotaLocalDate = '',
    this.quotaTimezone = 'UTC',
    this.quotaResetsAtUtc = '',
    int? used,
    int? limit,
    int? remaining,
    String? quotaDate,
    String? timezone,
    String? resetsAtUtc,
    this.quotaExceeded = false,
    this.freeFirstAnswerAvailable = false,
    this.freeFirstAnswerAvailableToday = false,
    this.freeFirstAnswerUsedToday = false,
    this.activeFirstQuestionId,
    this.activeFirstGoalId,
    this.pendingFirstQuestionId,
    this.pendingFirstGoalId,
    this.activeEmergencyChatId,
    this.activeEpisodeId,
    this.sosAvailable = true,
  }) : used = used ?? dailyMessagesUsed,
       limit = limit ?? dailyMessageLimit,
       remaining = remaining ?? dailyMessagesRemaining,
       quotaDate = quotaDate ?? quotaLocalDate,
       timezone = timezone ?? quotaTimezone,
       resetsAtUtc = resetsAtUtc ?? quotaResetsAtUtc;

  factory AthenaDailyQuotaStatusResponse.fromJson(Map<String, dynamic> json) {
    final limitVal =
        (json['daily_message_limit'] as num?)?.toInt() ??
        (json['limit'] as num?)?.toInt() ??
        5;
    final usedVal =
        (json['daily_messages_used'] as num?)?.toInt() ??
        (json['used'] as num?)?.toInt() ??
        0;
    final remVal =
        (json['daily_messages_remaining'] as num?)?.toInt() ??
        (json['remaining'] as num?)?.toInt() ??
        (limitVal - usedVal).clamp(0, limitVal);
    final localDateVal =
        (json['quota_local_date'] ?? json['quota_date'] ?? '') as String;
    final tzVal =
        (json['quota_timezone'] ?? json['timezone'] ?? 'UTC') as String;
    final resetsVal =
        (json['quota_resets_at_utc'] ?? json['resets_at_utc'] ?? '') as String;

    return AthenaDailyQuotaStatusResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      patientId: json['patient_id'] as String?,
      dailyMessageLimit: limitVal,
      dailyMessagesUsed: usedVal,
      dailyMessagesRemaining: remVal,
      quotaLocalDate: localDateVal,
      quotaTimezone: tzVal,
      quotaResetsAtUtc: resetsVal,
      used: (json['used'] as num?)?.toInt() ?? usedVal,
      limit: (json['limit'] as num?)?.toInt() ?? limitVal,
      remaining: (json['remaining'] as num?)?.toInt() ?? remVal,
      quotaDate: json['quota_date'] as String? ?? localDateVal,
      timezone: json['timezone'] as String? ?? tzVal,
      resetsAtUtc: json['resets_at_utc'] as String? ?? resetsVal,
      quotaExceeded: json['quota_exceeded'] == true || remVal <= 0,
      freeFirstAnswerAvailable: json['free_first_answer_available'] == true,
      freeFirstAnswerAvailableToday:
          json['free_first_answer_available_today'] == true,
      freeFirstAnswerUsedToday: json['free_first_answer_used_today'] == true,
      activeFirstQuestionId: json['active_first_question_id'] as String?,
      activeFirstGoalId: json['active_first_goal_id'] as String?,
      pendingFirstQuestionId: json['pending_first_question_id'] as String?,
      pendingFirstGoalId: json['pending_first_goal_id'] as String?,
      activeEmergencyChatId: json['active_emergency_chat_id'] as String?,
      activeEpisodeId: json['active_episode_id'] as String?,
      sosAvailable: json['sos_available'] != false,
    );
  }

  Map<String, dynamic> toJson() => {
    'cycle_id': cycleId,
    if (patientId != null) 'patient_id': patientId,
    'daily_message_limit': dailyMessageLimit,
    'daily_messages_used': dailyMessagesUsed,
    'daily_messages_remaining': dailyMessagesRemaining,
    'quota_local_date': quotaLocalDate,
    'quota_timezone': quotaTimezone,
    'quota_resets_at_utc': quotaResetsAtUtc,
    'used': used,
    'limit': limit,
    'remaining': remaining,
    'quota_date': quotaDate,
    'timezone': timezone,
    'resets_at_utc': resetsAtUtc,
    'quota_exceeded': quotaExceeded,
    'free_first_answer_available': freeFirstAnswerAvailable,
    'free_first_answer_available_today': freeFirstAnswerAvailableToday,
    'free_first_answer_used_today': freeFirstAnswerUsedToday,
    if (activeFirstQuestionId != null)
      'active_first_question_id': activeFirstQuestionId,
    if (activeFirstGoalId != null) 'active_first_goal_id': activeFirstGoalId,
    if (pendingFirstQuestionId != null)
      'pending_first_question_id': pendingFirstQuestionId,
    if (pendingFirstGoalId != null) 'pending_first_goal_id': pendingFirstGoalId,
    if (activeEmergencyChatId != null)
      'active_emergency_chat_id': activeEmergencyChatId,
    if (activeEpisodeId != null) 'active_episode_id': activeEpisodeId,
    'sos_available': sosAvailable,
  };
}

/// Sanitized response from Athena conversational turn.
/// Matches backend AthenaChatResponse schema.
@immutable
class AthenaChatResponse {
  final String reply;
  final bool emergencyTrigger;
  final String? emergencyNotice;
  final String cycleId;
  final int? sprintDay;
  final int? sprintNumber;
  final String messageId;
  final String? userMessageId;
  final String? chatId;
  final String? chatType;
  final String? episodeId;
  final bool emergencyTransitionRequired;
  final String? targetChatId;
  final int? delaySeconds;
  final String? sourceChatId;
  final String? transferMessageId;
  final AthenaEmergencyTransitionContract? emergencyTransition;
  final String? clinicalTask;
  final String? episodeStatus;
  final String? episodeResolutionState;
  final String createdAt;
  final String? questionId;
  final String? routineQuestionStatus;
  final int? remindersCount;
  // C5.4-C3-C Daily Message Quota, Free First Answer & Mixed-Intent Fields
  final int dailyMessageLimit;
  final int dailyMessagesUsed;
  final int dailyMessagesRemaining;
  final String? quotaLocalDate;
  final String? quotaTimezone;
  final String? quotaResetsAtUtc;
  final int used;
  final int limit;
  final int remaining;
  final String? quotaDate;
  final String? timezone;
  final String? resetsAtUtc;
  final bool quotaExceeded;
  final bool messageCounted;
  final bool freeFirstAnswerApplied;
  final List<String> messageIntents;
  final String? relatedQuestionId;
  final String? relatedGoalId;
  final AthenaDailyQuotaStatusResponse? quotaStatus;

  const AthenaChatResponse({
    required this.reply,
    this.emergencyTrigger = false,
    this.emergencyNotice,
    required this.cycleId,
    this.sprintDay,
    this.sprintNumber,
    required this.messageId,
    this.userMessageId,
    this.chatId,
    this.chatType,
    this.episodeId,
    this.emergencyTransitionRequired = false,
    this.targetChatId,
    this.delaySeconds,
    this.sourceChatId,
    this.transferMessageId,
    this.emergencyTransition,
    this.clinicalTask,
    this.episodeStatus,
    this.episodeResolutionState,
    required this.createdAt,
    this.questionId,
    this.routineQuestionStatus,
    this.remindersCount,
    this.dailyMessageLimit = 5,
    this.dailyMessagesUsed = 0,
    this.dailyMessagesRemaining = 5,
    this.quotaLocalDate,
    this.quotaTimezone,
    this.quotaResetsAtUtc,
    int? used,
    int? limit,
    int? remaining,
    this.quotaDate,
    this.timezone,
    this.resetsAtUtc,
    this.quotaExceeded = false,
    this.messageCounted = false,
    this.freeFirstAnswerApplied = false,
    this.messageIntents = const [],
    this.relatedQuestionId,
    this.relatedGoalId,
    this.quotaStatus,
  }) : used = used ?? dailyMessagesUsed,
       limit = limit ?? dailyMessageLimit,
       remaining = remaining ?? dailyMessagesRemaining;

  factory AthenaChatResponse.fromJson(Map<String, dynamic> json) {
    final limitVal =
        (json['daily_message_limit'] as num?)?.toInt() ??
        (json['limit'] as num?)?.toInt() ??
        5;
    final usedVal =
        (json['daily_messages_used'] as num?)?.toInt() ??
        (json['used'] as num?)?.toInt() ??
        0;
    final remVal =
        (json['daily_messages_remaining'] as num?)?.toInt() ??
        (json['remaining'] as num?)?.toInt() ??
        (limitVal - usedVal).clamp(0, limitVal);
    final intentsList = <String>[];
    if (json['message_intents'] is List) {
      for (final item in json['message_intents'] as List) {
        if (item != null) intentsList.add(item.toString());
      }
    }

    return AthenaChatResponse(
      reply: json['reply'] as String? ?? '',
      emergencyTrigger: json['emergency_trigger'] == true,
      emergencyNotice: json['emergency_notice'] as String?,
      cycleId: json['cycle_id'] as String? ?? '',
      sprintDay: json['sprint_day'] as int?,
      sprintNumber: (json['sprint_number'] as num?)?.toInt(),
      messageId: json['message_id'] as String? ?? '',
      userMessageId: json['user_message_id'] as String?,
      chatId: json['chat_id'] as String?,
      chatType: json['chat_type'] as String?,
      episodeId: json['episode_id'] as String?,
      emergencyTransitionRequired:
          json['emergency_transition_required'] == true,
      targetChatId: json['target_chat_id'] as String?,
      delaySeconds: (json['delay_seconds'] as num?)?.toInt(),
      sourceChatId: json['source_chat_id'] as String?,
      transferMessageId: json['transfer_message_id'] as String?,
      emergencyTransition: json['emergency_transition'] is Map
          ? AthenaEmergencyTransitionContract.fromJson(
              Map<String, dynamic>.from(json['emergency_transition'] as Map),
            )
          : null,
      clinicalTask: json['clinical_task'] as String?,
      episodeStatus: json['episode_status'] as String?,
      episodeResolutionState: json['episode_resolution_state'] as String?,
      createdAt: json['created_at'] as String? ?? '',
      questionId: json['question_id'] as String?,
      routineQuestionStatus: json['routine_question_status'] as String?,
      remindersCount: (json['reminders_count'] as num?)?.toInt(),
      dailyMessageLimit: limitVal,
      dailyMessagesUsed: usedVal,
      dailyMessagesRemaining: remVal,
      quotaLocalDate: json['quota_local_date'] as String?,
      quotaTimezone: json['quota_timezone'] as String?,
      quotaResetsAtUtc: json['quota_resets_at_utc'] as String?,
      used: (json['used'] as num?)?.toInt() ?? usedVal,
      limit: (json['limit'] as num?)?.toInt() ?? limitVal,
      remaining: (json['remaining'] as num?)?.toInt() ?? remVal,
      quotaDate: json['quota_date'] as String?,
      timezone: json['timezone'] as String?,
      resetsAtUtc: json['resets_at_utc'] as String?,
      quotaExceeded: json['quota_exceeded'] == true,
      messageCounted: json['message_counted'] == true,
      freeFirstAnswerApplied: json['free_first_answer_applied'] == true,
      messageIntents: intentsList,
      relatedQuestionId: json['related_question_id'] as String?,
      relatedGoalId: json['related_goal_id'] as String?,
      quotaStatus: json['quota_status'] is Map
          ? AthenaDailyQuotaStatusResponse.fromJson(
              Map<String, dynamic>.from(json['quota_status'] as Map),
            )
          : null,
    );
  }

  Map<String, dynamic> toJson() => {
    'reply': reply,
    'emergency_trigger': emergencyTrigger,
    if (emergencyNotice != null) 'emergency_notice': emergencyNotice,
    'cycle_id': cycleId,
    if (sprintDay != null) 'sprint_day': sprintDay,
    if (sprintNumber != null) 'sprint_number': sprintNumber,
    'message_id': messageId,
    if (userMessageId != null) 'user_message_id': userMessageId,
    if (chatId != null) 'chat_id': chatId,
    if (chatType != null) 'chat_type': chatType,
    if (episodeId != null) 'episode_id': episodeId,
    'emergency_transition_required': emergencyTransitionRequired,
    if (targetChatId != null) 'target_chat_id': targetChatId,
    if (delaySeconds != null) 'delay_seconds': delaySeconds,
    if (sourceChatId != null) 'source_chat_id': sourceChatId,
    if (transferMessageId != null) 'transfer_message_id': transferMessageId,
    if (emergencyTransition != null)
      'emergency_transition': emergencyTransition!.toJson(),
    if (clinicalTask != null) 'clinical_task': clinicalTask,
    if (episodeStatus != null) 'episode_status': episodeStatus,
    if (episodeResolutionState != null)
      'episode_resolution_state': episodeResolutionState,
    'created_at': createdAt,
    if (questionId != null) 'question_id': questionId,
    if (routineQuestionStatus != null)
      'routine_question_status': routineQuestionStatus,
    if (remindersCount != null) 'reminders_count': remindersCount,
    'daily_message_limit': dailyMessageLimit,
    'daily_messages_used': dailyMessagesUsed,
    'daily_messages_remaining': dailyMessagesRemaining,
    if (quotaLocalDate != null) 'quota_local_date': quotaLocalDate,
    if (quotaTimezone != null) 'quota_timezone': quotaTimezone,
    if (quotaResetsAtUtc != null) 'quota_resets_at_utc': quotaResetsAtUtc,
    'used': used,
    'limit': limit,
    'remaining': remaining,
    if (quotaDate != null) 'quota_date': quotaDate,
    if (timezone != null) 'timezone': timezone,
    if (resetsAtUtc != null) 'resets_at_utc': resetsAtUtc,
    'quota_exceeded': quotaExceeded,
    'message_counted': messageCounted,
    'free_first_answer_applied': freeFirstAnswerApplied,
    'message_intents': messageIntents,
    if (relatedQuestionId != null) 'related_question_id': relatedQuestionId,
    if (relatedGoalId != null) 'related_goal_id': relatedGoalId,
    if (quotaStatus != null) 'quota_status': quotaStatus!.toJson(),
  };
}

/// Single sanitized dialogue history message.
/// Matches backend AthenaChatMessageItem schema.
@immutable
class AthenaChatMessageItem {
  final String? messageId;
  final String sender; // 'user' or 'curator'
  final String text;
  final String timestamp;
  final String? chatId;
  final String? chatType;
  final int? weekNumber;
  final int? calendarDay;
  final String? episodeId;

  const AthenaChatMessageItem({
    this.messageId,
    required this.sender,
    required this.text,
    required this.timestamp,
    this.chatId,
    this.chatType,
    this.weekNumber,
    this.calendarDay,
    this.episodeId,
  });

  factory AthenaChatMessageItem.fromJson(Map<String, dynamic> json) {
    final rawId = json['message_id']?.toString().trim();
    return AthenaChatMessageItem(
      messageId: (rawId != null && rawId.isNotEmpty) ? rawId : null,
      sender: json['sender'] as String? ?? '',
      text: json['text'] as String? ?? '',
      timestamp: json['timestamp'] as String? ?? '',
      chatId: json['chat_id'] as String?,
      chatType: json['chat_type'] as String?,
      weekNumber: (json['week_number'] as num?)?.toInt(),
      calendarDay: (json['calendar_day'] as num?)?.toInt(),
      episodeId: json['episode_id'] as String?,
    );
  }

  Map<String, dynamic> toJson() => {
    if (messageId != null && messageId!.isNotEmpty) 'message_id': messageId,
    'sender': sender,
    'text': text,
    'timestamp': timestamp,
    if (chatId != null) 'chat_id': chatId,
    if (chatType != null) 'chat_type': chatType,
    if (weekNumber != null) 'week_number': weekNumber,
    if (calendarDay != null) 'calendar_day': calendarDay,
    if (episodeId != null) 'episode_id': episodeId,
  };
}

/// Dialogue history of active cycle (or specific thread).
/// Matches backend AthenaChatHistoryResponse schema.
@immutable
class AthenaChatHistoryResponse {
  final String cycleId;
  final List<AthenaChatMessageItem> messages;
  final String? chatId;
  final String? chatType;
  final String? threadStatus;
  final List<AthenaChatThreadRecord> threads;
  final String? activeWeeklyChatId;
  final int? activeWeeklyWeekNumber;
  final String? activeEmergencyChatId;
  final bool weeklyRolloverPending;
  final String weeklyRolloverStatus;
  final int? rolloverFromWeek;
  final int? rolloverToWeek;
  final AthenaDailyQuotaStatusResponse? quotaStatus;

  const AthenaChatHistoryResponse({
    required this.cycleId,
    this.messages = const [],
    this.chatId,
    this.chatType,
    this.threadStatus,
    this.threads = const [],
    this.activeWeeklyChatId,
    this.activeWeeklyWeekNumber,
    this.activeEmergencyChatId,
    this.weeklyRolloverPending = false,
    this.weeklyRolloverStatus = 'idle',
    this.rolloverFromWeek,
    this.rolloverToWeek,
    this.quotaStatus,
  });

  factory AthenaChatHistoryResponse.fromJson(Map<String, dynamic> json) {
    final list = <AthenaChatMessageItem>[];
    if (json['messages'] is List) {
      for (final item in json['messages'] as List) {
        if (item is Map) {
          list.add(
            AthenaChatMessageItem.fromJson(Map<String, dynamic>.from(item)),
          );
        }
      }
    }
    final threadsList = <AthenaChatThreadRecord>[];
    if (json['threads'] is List) {
      for (final item in json['threads'] as List) {
        if (item is Map) {
          threadsList.add(
            AthenaChatThreadRecord.fromJson(Map<String, dynamic>.from(item)),
          );
        }
      }
    }
    return AthenaChatHistoryResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      messages: list,
      chatId: json['chat_id'] as String?,
      chatType: json['chat_type'] as String?,
      threadStatus: json['thread_status'] as String?,
      threads: threadsList,
      activeWeeklyChatId: json['active_weekly_chat_id'] as String?,
      activeWeeklyWeekNumber:
          (json['active_weekly_week_number'] as num?)?.toInt(),
      activeEmergencyChatId: json['active_emergency_chat_id'] as String?,
      weeklyRolloverPending: json['weekly_rollover_pending'] == true,
      weeklyRolloverStatus:
          json['weekly_rollover_status'] as String? ?? 'idle',
      rolloverFromWeek: (json['rollover_from_week'] as num?)?.toInt(),
      rolloverToWeek: (json['rollover_to_week'] as num?)?.toInt(),
      quotaStatus: json['quota_status'] is Map
          ? AthenaDailyQuotaStatusResponse.fromJson(
              Map<String, dynamic>.from(json['quota_status'] as Map),
            )
          : null,
    );
  }

  Map<String, dynamic> toJson() => {
    'cycle_id': cycleId,
    'messages': messages.map((m) => m.toJson()).toList(),
    if (chatId != null) 'chat_id': chatId,
    if (chatType != null) 'chat_type': chatType,
    if (threadStatus != null) 'thread_status': threadStatus,
    'threads': threads.map((t) => t.toJson()).toList(),
    if (activeWeeklyChatId != null)
      'active_weekly_chat_id': activeWeeklyChatId,
    if (activeWeeklyWeekNumber != null)
      'active_weekly_week_number': activeWeeklyWeekNumber,
    if (activeEmergencyChatId != null)
      'active_emergency_chat_id': activeEmergencyChatId,
    'weekly_rollover_pending': weeklyRolloverPending,
    'weekly_rollover_status': weeklyRolloverStatus,
    if (rolloverFromWeek != null) 'rollover_from_week': rolloverFromWeek,
    if (rolloverToWeek != null) 'rollover_to_week': rolloverToWeek,
    if (quotaStatus != null) 'quota_status': quotaStatus!.toJson(),
  };
}

/// Authoritative list of weekly and emergency chat threads and rollover status for a cycle.
/// Matches backend `AthenaChatThreadListResponse` (`GET /api/v1/client/chat/athena/threads`).
@immutable
class AthenaChatThreadListResponse {
  final String cycleId;
  final List<AthenaChatThreadRecord> threads;
  final String? activeWeeklyChatId;
  final int? activeWeeklyWeekNumber;
  final String? activeEmergencyChatId;
  final bool weeklyRolloverPending;
  final String weeklyRolloverStatus;
  final int? rolloverFromWeek;
  final int? rolloverToWeek;
  final AthenaDailyQuotaStatusResponse? quotaStatus;

  const AthenaChatThreadListResponse({
    required this.cycleId,
    this.threads = const [],
    this.activeWeeklyChatId,
    this.activeWeeklyWeekNumber,
    this.activeEmergencyChatId,
    this.weeklyRolloverPending = false,
    this.weeklyRolloverStatus = 'idle',
    this.rolloverFromWeek,
    this.rolloverToWeek,
    this.quotaStatus,
  });

  factory AthenaChatThreadListResponse.fromJson(Map<String, dynamic> json) {
    final threadsList = <AthenaChatThreadRecord>[];
    if (json['threads'] is List) {
      for (final item in json['threads'] as List) {
        if (item is Map) {
          threadsList.add(
            AthenaChatThreadRecord.fromJson(Map<String, dynamic>.from(item)),
          );
        }
      }
    }
    return AthenaChatThreadListResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      threads: threadsList,
      activeWeeklyChatId: json['active_weekly_chat_id'] as String?,
      activeWeeklyWeekNumber:
          (json['active_weekly_week_number'] as num?)?.toInt(),
      activeEmergencyChatId: json['active_emergency_chat_id'] as String?,
      weeklyRolloverPending: json['weekly_rollover_pending'] == true,
      weeklyRolloverStatus:
          json['weekly_rollover_status'] as String? ?? 'idle',
      rolloverFromWeek: (json['rollover_from_week'] as num?)?.toInt(),
      rolloverToWeek: (json['rollover_to_week'] as num?)?.toInt(),
      quotaStatus: json['quota_status'] is Map
          ? AthenaDailyQuotaStatusResponse.fromJson(
              Map<String, dynamic>.from(json['quota_status'] as Map),
            )
          : null,
    );
  }

  Map<String, dynamic> toJson() => {
    'cycle_id': cycleId,
    'threads': threads.map((t) => t.toJson()).toList(),
    if (activeWeeklyChatId != null)
      'active_weekly_chat_id': activeWeeklyChatId,
    if (activeWeeklyWeekNumber != null)
      'active_weekly_week_number': activeWeeklyWeekNumber,
    if (activeEmergencyChatId != null)
      'active_emergency_chat_id': activeEmergencyChatId,
    'weekly_rollover_pending': weeklyRolloverPending,
    'weekly_rollover_status': weeklyRolloverStatus,
    if (rolloverFromWeek != null) 'rollover_from_week': rolloverFromWeek,
    if (rolloverToWeek != null) 'rollover_to_week': rolloverToWeek,
    if (quotaStatus != null) 'quota_status': quotaStatus!.toJson(),
  };
}

/// Client request to initiate or cancel Manual SOS Emergency Chat (`POST /api/v1/client/chat/athena/emergency/sos`).
/// Matches backend `AthenaManualSosRequest` schema.
@immutable
class AthenaManualSosRequest {
  final String? action;
  final bool confirmed;
  final String? cycleId;
  final String? initialMessage;
  final String? idempotencyKey;

  const AthenaManualSosRequest({
    this.action,
    this.confirmed = false,
    this.cycleId,
    this.initialMessage,
    this.idempotencyKey,
  });

  factory AthenaManualSosRequest.confirm({
    String action = 'I understand — Start Emergency Chat',
    String? initialMessage,
    String? idempotencyKey,
    String? cycleId,
  }) {
    return AthenaManualSosRequest(
      action: action,
      confirmed: true,
      cycleId: cycleId,
      initialMessage: initialMessage,
      idempotencyKey: idempotencyKey ?? AthenaChatRequest.generateUuidV4(),
    );
  }

  factory AthenaManualSosRequest.cancel({
    String action = 'Cancel',
    String? cycleId,
  }) {
    return AthenaManualSosRequest(
      action: action,
      confirmed: false,
      cycleId: cycleId,
    );
  }

  factory AthenaManualSosRequest.fromJson(Map<String, dynamic> json) {
    return AthenaManualSosRequest(
      action: json['action'] as String?,
      confirmed: json['confirmed'] == true,
      cycleId: json['cycle_id'] as String?,
      initialMessage: json['initial_message'] as String?,
      idempotencyKey: json['idempotency_key'] as String?,
    );
  }

  Map<String, dynamic> toJson() => {
    if (action != null && action!.trim().isNotEmpty) 'action': action!.trim(),
    'confirmed': confirmed,
    if (cycleId != null && cycleId!.trim().isNotEmpty)
      'cycle_id': cycleId!.trim(),
    if (initialMessage != null && initialMessage!.trim().isNotEmpty)
      'initial_message': initialMessage!.trim(),
    if (idempotencyKey != null && idempotencyKey!.trim().isNotEmpty)
      'idempotency_key': idempotencyKey!.trim(),
  };
}

/// Server response for Manual SOS confirmation or cancellation.
/// Matches backend `AthenaManualSosResponse` schema.
@immutable
class AthenaManualSosResponse {
  final String status;
  final bool confirmed;
  final bool started;
  final bool cancelled;
  final bool episodeCreated;
  final bool geminiCalled;
  final String cycleId;
  final String? triggerKind;
  final String? episodeId;
  final String? targetChatId;
  final String? chatId;
  final String? emergencyChatId;
  final String? chatType;
  final String? threadStatus;
  final String? episodeStatus;
  final String? medicalResolutionStatus;
  final String? closureReason;
  final String? clinicalTask;
  final String? reply;
  final String? messageId;
  final bool emergencyTrigger;
  final bool redFlags;
  final String? clinicalStatus;
  final bool messageCounted;
  final String confirmationTitle;
  final String confirmationWarningText;
  final String warningText;
  final String confirmActionLabel;
  final String cancelActionLabel;
  final int dailyMessageLimit;
  final int dailyMessagesUsed;
  final int dailyMessagesRemaining;
  final String? quotaLocalDate;
  final String? quotaTimezone;
  final String? quotaResetsAtUtc;
  final String createdAt;
  final AthenaDailyQuotaStatusResponse? quotaStatus;

  const AthenaManualSosResponse({
    this.status = 'started',
    this.confirmed = false,
    this.started = false,
    this.cancelled = false,
    this.episodeCreated = false,
    this.geminiCalled = false,
    required this.cycleId,
    this.triggerKind = 'manual_sos',
    this.episodeId,
    this.targetChatId,
    this.chatId,
    this.emergencyChatId,
    this.chatType,
    this.threadStatus,
    this.episodeStatus,
    this.medicalResolutionStatus,
    this.closureReason,
    this.clinicalTask,
    this.reply,
    this.messageId,
    this.emergencyTrigger = false,
    this.redFlags = false,
    this.clinicalStatus,
    this.messageCounted = false,
    this.confirmationTitle = 'Emergency Athena (SOS)',
    this.confirmationWarningText = '',
    this.warningText = '',
    this.confirmActionLabel = 'I understand — Start Emergency Chat',
    this.cancelActionLabel = 'Cancel',
    this.dailyMessageLimit = 5,
    this.dailyMessagesUsed = 0,
    this.dailyMessagesRemaining = 5,
    this.quotaLocalDate,
    this.quotaTimezone,
    this.quotaResetsAtUtc,
    required this.createdAt,
    this.quotaStatus,
  });

  String? get resolvedEmergencyChatId =>
      (targetChatId != null && targetChatId!.trim().isNotEmpty)
          ? targetChatId!.trim()
          : ((emergencyChatId != null && emergencyChatId!.trim().isNotEmpty)
              ? emergencyChatId!.trim()
              : ((chatId != null && chatId!.trim().isNotEmpty)
                  ? chatId!.trim()
                  : null));

  factory AthenaManualSosResponse.fromJson(Map<String, dynamic> json) {
    return AthenaManualSosResponse(
      status: json['status'] as String? ?? 'started',
      confirmed: json['confirmed'] == true,
      started: json['started'] == true,
      cancelled: json['cancelled'] == true,
      episodeCreated: json['episode_created'] == true,
      geminiCalled: json['gemini_called'] == true,
      cycleId: json['cycle_id'] as String? ?? '',
      triggerKind: json['trigger_kind'] as String?,
      episodeId: json['episode_id'] as String?,
      targetChatId: json['target_chat_id'] as String?,
      chatId: json['chat_id'] as String?,
      emergencyChatId: json['emergency_chat_id'] as String?,
      chatType: json['chat_type'] as String?,
      threadStatus: json['thread_status'] as String?,
      episodeStatus: json['episode_status'] as String?,
      medicalResolutionStatus: json['medical_resolution_status'] as String?,
      closureReason: json['closure_reason'] as String?,
      clinicalTask: json['clinical_task'] as String?,
      reply: json['reply'] as String?,
      messageId: json['message_id'] as String?,
      emergencyTrigger: json['emergency_trigger'] == true,
      redFlags: json['red_flags'] == true,
      clinicalStatus: json['clinical_status'] as String?,
      messageCounted: json['message_counted'] == true,
      confirmationTitle:
          json['confirmation_title'] as String? ?? 'Emergency Athena (SOS)',
      confirmationWarningText:
          json['confirmation_warning_text'] as String? ?? '',
      warningText: json['warning_text'] as String? ?? '',
      confirmActionLabel:
          json['confirm_action_label'] as String? ??
          'I understand — Start Emergency Chat',
      cancelActionLabel: json['cancel_action_label'] as String? ?? 'Cancel',
      dailyMessageLimit:
          (json['daily_message_limit'] as num?)?.toInt() ?? 5,
      dailyMessagesUsed:
          (json['daily_messages_used'] as num?)?.toInt() ?? 0,
      dailyMessagesRemaining:
          (json['daily_messages_remaining'] as num?)?.toInt() ?? 5,
      quotaLocalDate: json['quota_local_date'] as String?,
      quotaTimezone: json['quota_timezone'] as String?,
      quotaResetsAtUtc: json['quota_resets_at_utc'] as String?,
      createdAt: json['created_at'] as String? ?? '',
      quotaStatus: json['quota_status'] is Map
          ? AthenaDailyQuotaStatusResponse.fromJson(
              Map<String, dynamic>.from(json['quota_status'] as Map),
            )
          : null,
    );
  }

  Map<String, dynamic> toJson() => {
    'status': status,
    'confirmed': confirmed,
    'started': started,
    'cancelled': cancelled,
    'episode_created': episodeCreated,
    'gemini_called': geminiCalled,
    'cycle_id': cycleId,
    if (triggerKind != null) 'trigger_kind': triggerKind,
    if (episodeId != null) 'episode_id': episodeId,
    if (targetChatId != null) 'target_chat_id': targetChatId,
    if (chatId != null) 'chat_id': chatId,
    if (emergencyChatId != null) 'emergency_chat_id': emergencyChatId,
    if (chatType != null) 'chat_type': chatType,
    if (threadStatus != null) 'thread_status': threadStatus,
    if (episodeStatus != null) 'episode_status': episodeStatus,
    if (medicalResolutionStatus != null)
      'medical_resolution_status': medicalResolutionStatus,
    if (closureReason != null) 'closure_reason': closureReason,
    if (clinicalTask != null) 'clinical_task': clinicalTask,
    if (reply != null) 'reply': reply,
    if (messageId != null) 'message_id': messageId,
    'emergency_trigger': emergencyTrigger,
    'red_flags': redFlags,
    if (clinicalStatus != null) 'clinical_status': clinicalStatus,
    'message_counted': messageCounted,
    'confirmation_title': confirmationTitle,
    'confirmation_warning_text': confirmationWarningText,
    'warning_text': warningText,
    'confirm_action_label': confirmActionLabel,
    'cancel_action_label': cancelActionLabel,
    'daily_message_limit': dailyMessageLimit,
    'daily_messages_used': dailyMessagesUsed,
    'daily_messages_remaining': dailyMessagesRemaining,
    if (quotaLocalDate != null) 'quota_local_date': quotaLocalDate,
    if (quotaTimezone != null) 'quota_timezone': quotaTimezone,
    if (quotaResetsAtUtc != null) 'quota_resets_at_utc': quotaResetsAtUtc,
    'created_at': createdAt,
    if (quotaStatus != null) 'quota_status': quotaStatus!.toJson(),
  };
}

/// Explicit client request to close an active Athena emergency episode (`POST /api/v1/client/chat/athena/emergency/close`).
/// Matches backend `AthenaEmergencyEpisodeCloseRequest` schema.
@immutable
class AthenaEmergencyEpisodeCloseRequest {
  final String? episodeId;
  final String? chatId;
  final String closureInitiator;
  final String closureReason;
  final String? medicalResolutionStatus;
  final String? patientMessage;
  final bool? dangerSignsPersist;
  final bool? dangerSignsAtClosure;
  final String? idempotencyKey;

  const AthenaEmergencyEpisodeCloseRequest({
    this.episodeId,
    this.chatId,
    this.closureInitiator = 'patient',
    this.closureReason = 'patient_initiated_exit',
    this.medicalResolutionStatus,
    this.patientMessage,
    this.dangerSignsPersist,
    this.dangerSignsAtClosure,
    this.idempotencyKey,
  });

  factory AthenaEmergencyEpisodeCloseRequest.fromJson(
    Map<String, dynamic> json,
  ) {
    return AthenaEmergencyEpisodeCloseRequest(
      episodeId: json['episode_id'] as String?,
      chatId: json['chat_id'] as String?,
      closureInitiator: json['closure_initiator'] as String? ?? 'patient',
      closureReason:
          json['closure_reason'] as String? ?? 'patient_initiated_exit',
      medicalResolutionStatus: json['medical_resolution_status'] as String?,
      patientMessage: json['patient_message'] as String?,
      dangerSignsPersist: json['danger_signs_persist'] as bool?,
      dangerSignsAtClosure: json['danger_signs_at_closure'] as bool?,
      idempotencyKey: json['idempotency_key'] as String?,
    );
  }

  Map<String, dynamic> toJson() => {
    if (episodeId != null && episodeId!.trim().isNotEmpty)
      'episode_id': episodeId!.trim(),
    if (chatId != null && chatId!.trim().isNotEmpty)
      'chat_id': chatId!.trim(),
    'closure_initiator': closureInitiator,
    'closure_reason': closureReason,
    if (medicalResolutionStatus != null &&
        medicalResolutionStatus!.trim().isNotEmpty)
      'medical_resolution_status': medicalResolutionStatus!.trim(),
    if (patientMessage != null && patientMessage!.trim().isNotEmpty)
      'patient_message': patientMessage!.trim(),
    if (dangerSignsPersist != null)
      'danger_signs_persist': dangerSignsPersist,
    if (dangerSignsAtClosure != null)
      'danger_signs_at_closure': dangerSignsAtClosure,
    if (idempotencyKey != null && idempotencyKey!.trim().isNotEmpty)
      'idempotency_key': idempotencyKey!.trim(),
  };
}

/// Sanitized server response after explicitly closing an emergency episode.
/// Matches backend `AthenaEmergencyEpisodeCloseResponse` schema.
@immutable
class AthenaEmergencyEpisodeCloseResponse {
  final String cycleId;
  final String episodeId;
  final String chatId;
  final String? emergencyChatId;
  final String threadStatus;
  final String episodeStatus;
  final String triggerKind;
  final String closureReason;
  final String closureInitiator;
  final String medicalResolutionStatus;
  final bool dangerSignsAtClosure;
  final String? closingMessageId;
  final String? closingWarningMessage;
  final String? warningMessage;
  final String? reply;
  final String? activeWeeklyChatId;
  final String closedAtUtc;

  const AthenaEmergencyEpisodeCloseResponse({
    required this.cycleId,
    required this.episodeId,
    required this.chatId,
    this.emergencyChatId,
    this.threadStatus = 'archived_read_only',
    this.episodeStatus = 'closed',
    this.triggerKind = 'conversational_emergency',
    required this.closureReason,
    required this.closureInitiator,
    required this.medicalResolutionStatus,
    this.dangerSignsAtClosure = false,
    this.closingMessageId,
    this.closingWarningMessage,
    this.warningMessage,
    this.reply,
    this.activeWeeklyChatId,
    required this.closedAtUtc,
  });

  factory AthenaEmergencyEpisodeCloseResponse.fromJson(
    Map<String, dynamic> json,
  ) {
    return AthenaEmergencyEpisodeCloseResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      episodeId: json['episode_id'] as String? ?? '',
      chatId: json['chat_id'] as String? ?? '',
      emergencyChatId: json['emergency_chat_id'] as String?,
      threadStatus:
          json['thread_status'] as String? ?? 'archived_read_only',
      episodeStatus: json['episode_status'] as String? ?? 'closed',
      triggerKind:
          json['trigger_kind'] as String? ?? 'conversational_emergency',
      closureReason:
          json['closure_reason'] as String? ?? 'patient_initiated_exit',
      closureInitiator: json['closure_initiator'] as String? ?? 'patient',
      medicalResolutionStatus:
          json['medical_resolution_status'] as String? ??
          'patient_exited_unresolved',
      dangerSignsAtClosure: json['danger_signs_at_closure'] == true,
      closingMessageId: json['closing_message_id'] as String?,
      closingWarningMessage: json['closing_warning_message'] as String?,
      warningMessage: json['warning_message'] as String?,
      reply: json['reply'] as String?,
      activeWeeklyChatId: json['active_weekly_chat_id'] as String?,
      closedAtUtc: json['closed_at_utc'] as String? ?? '',
    );
  }

  Map<String, dynamic> toJson() => {
    'cycle_id': cycleId,
    'episode_id': episodeId,
    'chat_id': chatId,
    if (emergencyChatId != null) 'emergency_chat_id': emergencyChatId,
    'thread_status': threadStatus,
    'episode_status': episodeStatus,
    'trigger_kind': triggerKind,
    'closure_reason': closureReason,
    'closure_initiator': closureInitiator,
    'medical_resolution_status': medicalResolutionStatus,
    'danger_signs_at_closure': dangerSignsAtClosure,
    if (closingMessageId != null) 'closing_message_id': closingMessageId,
    if (closingWarningMessage != null)
      'closing_warning_message': closingWarningMessage,
    if (warningMessage != null) 'warning_message': warningMessage,
    if (reply != null) 'reply': reply,
    if (activeWeeklyChatId != null)
      'active_weekly_chat_id': activeWeeklyChatId,
    'closed_at_utc': closedAtUtc,
  };
}

/// Represents a laboratory document page/file prepared for upload.
@immutable
class LabUploadFileItem {
  static const List<String> supportedExtensions = [
    'pdf',
    'jpg',
    'jpeg',
    'png',
    'webp',
    'heic',
    'heif',
  ];

  final String filename;
  final List<int> bytes;
  final String mimeType;

  LabUploadFileItem({
    required this.filename,
    required this.bytes,
    String? mimeType,
  }) : mimeType = mimeType ?? resolveMimeType(filename, bytes);

  bool get isPdf => mimeType == 'application/pdf';

  static bool hasPdfMagicBytes(List<int> bytes) {
    return bytes.length >= 4 &&
        bytes[0] == 0x25 && // '%'
        bytes[1] == 0x50 && // 'P'
        bytes[2] == 0x44 && // 'D'
        bytes[3] == 0x46;   // 'F'
  }

  static bool isSupportedExtension(String filename) {
    final lower = filename.toLowerCase().trim();
    return lower.endsWith('.pdf') ||
        lower.endsWith('.jpg') ||
        lower.endsWith('.jpeg') ||
        lower.endsWith('.png') ||
        lower.endsWith('.webp') ||
        lower.endsWith('.heic') ||
        lower.endsWith('.heif');
  }

  static String resolveMimeType(String filename, List<int> bytes) {
    if (hasPdfMagicBytes(bytes)) {
      return 'application/pdf';
    }
    if (bytes.length >= 3 && bytes[0] == 0xFF && bytes[1] == 0xD8 && bytes[2] == 0xFF) {
      return 'image/jpeg';
    }
    if (bytes.length >= 8 &&
        bytes[0] == 0x89 && bytes[1] == 0x50 && bytes[2] == 0x4E && bytes[3] == 0x47 &&
        bytes[4] == 0x0D && bytes[5] == 0x0A && bytes[6] == 0x1A && bytes[7] == 0x0A) {
      return 'image/png';
    }
    if (bytes.length >= 12 &&
        bytes[0] == 0x52 && bytes[1] == 0x49 && bytes[2] == 0x46 && bytes[3] == 0x46 &&
        bytes[8] == 0x57 && bytes[9] == 0x45 && bytes[10] == 0x42 && bytes[11] == 0x50) {
      return 'image/webp';
    }
    if (bytes.length >= 8 &&
        bytes[4] == 0x66 && bytes[5] == 0x74 && bytes[6] == 0x79 && bytes[7] == 0x70) {
      return 'image/heic';
    }
    final lower = filename.toLowerCase();
    if (lower.endsWith('.pdf')) return 'application/pdf';
    if (lower.endsWith('.png')) return 'image/png';
    if (lower.endsWith('.webp')) return 'image/webp';
    if (lower.endsWith('.heic') || lower.endsWith('.heif')) return 'image/heic';
    if (lower.endsWith('.jpg') || lower.endsWith('.jpeg')) return 'image/jpeg';
    return 'application/octet-stream';
  }

  static bool isSupportedFormat(String filename, List<int> bytes) {
    if (!isSupportedExtension(filename)) return false;
    if (bytes.isEmpty) return false;
    final lower = filename.toLowerCase().trim();
    if (lower.endsWith('.pdf')) {
      // Strictly validate real %PDF magic bytes so corrupted or forged PDFs are rejected.
      return hasPdfMagicBytes(bytes);
    }
    // Reject PDF bytes disguised under an image extension.
    if (hasPdfMagicBytes(bytes)) return false;
    final mime = resolveMimeType(filename, bytes);
    return mime == 'image/jpeg' ||
        mime == 'image/png' ||
        mime == 'image/webp' ||
        mime == 'image/heic';
  }

  static Future<LabUploadFileItem> fromXFile(XFile file) async {
    final fileBytes = await file.readAsBytes();
    final resolvedName = file.name.isNotEmpty
        ? file.name
        : (file.path.isNotEmpty
            ? file.path.split(RegExp(r'[\\/]')).last
            : (hasPdfMagicBytes(fileBytes) ? 'document.pdf' : 'page.jpg'));
    return LabUploadFileItem(
      filename: resolvedName,
      bytes: fileBytes,
    );
  }
}

/// Metadata describing the recognized laboratory document.
@immutable
class VisionOcrDocumentMetadata {
  final String? sampleDate;
  final String? issueDate;
  final String? laboratoryName;
  final String? orderId;
  final String? documentFingerprint;
  final int pageCount;
  final String? notes;

  const VisionOcrDocumentMetadata({
    this.sampleDate,
    this.issueDate,
    this.laboratoryName,
    this.orderId,
    this.documentFingerprint,
    this.pageCount = 1,
    this.notes,
  });

  factory VisionOcrDocumentMetadata.fromJson(Map<String, dynamic> json) {
    return VisionOcrDocumentMetadata(
      sampleDate: json['sample_date'] as String?,
      issueDate: json['issue_date'] as String?,
      laboratoryName: json['laboratory_name'] as String?,
      orderId: json['order_id'] as String?,
      documentFingerprint: json['document_fingerprint'] as String?,
      pageCount: json['page_count'] as int? ?? 1,
      notes: json['notes'] as String?,
    );
  }

  Map<String, dynamic> toJson() => {
    if (sampleDate != null) 'sample_date': sampleDate,
    if (issueDate != null) 'issue_date': issueDate,
    if (laboratoryName != null) 'laboratory_name': laboratoryName,
    if (orderId != null) 'order_id': orderId,
    if (documentFingerprint != null) 'document_fingerprint': documentFingerprint,
    'page_count': pageCount,
    if (notes != null) 'notes': notes,
  };
}

/// Single recognized laboratory marker from Vision OCR.
@immutable
class VisionOcrMarkerItem {
  final String originalName;
  final String markerKey;
  final String rawValue;
  final double? numericValue;
  final String? unit;
  final LabReferenceRange? referenceRange;
  final String? sampleDate;
  final String categoryId;
  final String? category;
  final bool isUncertain;
  final String? uncertaintyNote;
  final bool isCriticalFlag;
  final bool requiresUserVerification;
  final bool isRecognitionAmbiguous;

  const VisionOcrMarkerItem({
    required this.originalName,
    required this.markerKey,
    required this.rawValue,
    this.numericValue,
    this.unit,
    this.referenceRange,
    this.sampleDate,
    this.categoryId = 'other',
    this.category,
    this.isUncertain = false,
    this.uncertaintyNote,
    this.isCriticalFlag = false,
    this.requiresUserVerification = false,
    this.isRecognitionAmbiguous = false,
  });

  factory VisionOcrMarkerItem.fromJson(Map<String, dynamic> json) {
    final rawCatId = (json['category_id'] as String?)?.trim();
    final rawLegacyCat = (json['category'] as String?)?.trim();
    return VisionOcrMarkerItem(
      originalName: json['original_name'] as String? ?? '',
      markerKey: json['marker_key'] as String? ?? '',
      rawValue: json['raw_value']?.toString() ?? '',
      numericValue: (json['numeric_value'] as num?)?.toDouble(),
      unit: json['unit'] as String?,
      referenceRange: json['reference_range'] != null
          ? LabReferenceRange.fromJson(
              Map<String, dynamic>.from(json['reference_range'] as Map),
            )
          : null,
      sampleDate: json['sample_date'] as String?,
      categoryId: (rawCatId != null && rawCatId.isNotEmpty)
          ? rawCatId
          : ((rawLegacyCat != null && rawLegacyCat.isNotEmpty)
              ? rawLegacyCat
              : 'other'),
      category: rawLegacyCat,
      isUncertain: json['is_uncertain'] == true,
      uncertaintyNote: json['uncertainty_note'] as String?,
      isCriticalFlag: json['is_critical_flag'] == true,
      requiresUserVerification: json['requires_user_verification'] == true,
      isRecognitionAmbiguous: json['is_recognition_ambiguous'] == true,
    );
  }

  Map<String, dynamic> toJson() => {
    'original_name': originalName,
    'marker_key': markerKey,
    'raw_value': rawValue,
    if (numericValue != null) 'numeric_value': numericValue,
    if (unit != null) 'unit': unit,
    if (referenceRange != null) 'reference_range': referenceRange!.toJson(),
    if (sampleDate != null) 'sample_date': sampleDate,
    'category_id': categoryId,
    if (category != null) 'category': category,
    'is_uncertain': isUncertain,
    if (uncertaintyNote != null) 'uncertainty_note': uncertaintyNote,
    'is_critical_flag': isCriticalFlag,
    'requires_user_verification': requiresUserVerification,
    'is_recognition_ambiguous': isRecognitionAmbiguous,
  };
}

/// Safe client confirmation response after Vision OCR processing and ledger synchronization.
/// Matches server `LabVisionIntakeClientResponse` schema (C2-D3.2).
@immutable
class LabVisionIntakeClientResponse {
  final String cycleId;
  final String? patientId;
  final String? operationId;
  final String? reportId;
  final String? documentFingerprint;
  final String? operationSignature;
  final String? idempotencyKey;
  final bool idempotentReplay;
  final bool isInFlight;
  final String status;
  final bool hasPartialErrors;
  final int processedDocumentsCount;
  final int failedDocumentsCount;
  final int ledgerVersion;
  final int extractedCount;
  final int confirmedCount;
  final int requiresVerificationCount;
  final VisionOcrDocumentMetadata? documentMetadata;
  final List<VisionOcrMarkerItem> markers;
  final List<VisionOcrMarkerItem> confirmedMarkers;
  final List<VisionOcrMarkerItem> unconfirmedMarkers;
  final List<LabDocumentStatusSummary> documents;
  final bool hasUnreviewedLabChanges;
  final String? privacyNotice;

  const LabVisionIntakeClientResponse({
    required this.cycleId,
    this.patientId,
    this.operationId,
    this.reportId,
    this.documentFingerprint,
    this.operationSignature,
    this.idempotencyKey,
    this.idempotentReplay = false,
    this.isInFlight = false,
    this.status = 'processed',
    this.hasPartialErrors = false,
    this.processedDocumentsCount = 0,
    this.failedDocumentsCount = 0,
    required this.ledgerVersion,
    required this.extractedCount,
    int? confirmedCount,
    this.requiresVerificationCount = 0,
    this.documentMetadata,
    this.markers = const [],
    this.confirmedMarkers = const [],
    this.unconfirmedMarkers = const [],
    this.documents = const [],
    this.hasUnreviewedLabChanges = true,
    this.privacyNotice,
  }) : confirmedCount = confirmedCount ?? confirmedMarkers.length;

  bool get isPartialSuccess =>
      status == 'partial_success' || hasPartialErrors || failedDocumentsCount > 0;

  factory LabVisionIntakeClientResponse.fromJson(Map<String, dynamic> json) {
    final markersList = <VisionOcrMarkerItem>[];
    if (json['markers'] is List) {
      for (final item in json['markers'] as List) {
        if (item is Map) {
          markersList.add(VisionOcrMarkerItem.fromJson(Map<String, dynamic>.from(item)));
        }
      }
    }

    final confirmedList = <VisionOcrMarkerItem>[];
    if (json['confirmed_markers'] is List) {
      for (final item in json['confirmed_markers'] as List) {
        if (item is Map) {
          confirmedList.add(VisionOcrMarkerItem.fromJson(Map<String, dynamic>.from(item)));
        }
      }
    }

    final unconfirmedList = <VisionOcrMarkerItem>[];
    if (json['unconfirmed_markers'] is List) {
      for (final item in json['unconfirmed_markers'] as List) {
        if (item is Map) {
          unconfirmedList.add(VisionOcrMarkerItem.fromJson(Map<String, dynamic>.from(item)));
        }
      }
    }

    final docsList = <LabDocumentStatusSummary>[];
    if (json['documents'] is List) {
      for (final item in json['documents'] as List) {
        if (item is Map) {
          docsList.add(LabDocumentStatusSummary.fromJson(Map<String, dynamic>.from(item)));
        }
      }
    }

    final int failedDocs = (json['failed_documents_count'] as num?)?.toInt() ??
        docsList.where((d) => d.hasError).length;
    final int processedDocs =
        (json['processed_documents_count'] as num?)?.toInt() ??
            docsList.where((d) => !d.hasError).length;
    final String parsedStatus = json['status'] as String? ?? 'processed';

    return LabVisionIntakeClientResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      patientId: json['patient_id'] as String?,
      operationId: json['operation_id'] as String?,
      reportId: json['report_id'] as String?,
      documentFingerprint: json['document_fingerprint'] as String?,
      operationSignature: json['operation_signature'] as String?,
      idempotencyKey: json['idempotency_key'] as String?,
      idempotentReplay: json['idempotent_replay'] == true,
      isInFlight: json['is_in_flight'] == true,
      status: parsedStatus,
      hasPartialErrors: json['has_partial_errors'] == true ||
          parsedStatus == 'partial_success' ||
          failedDocs > 0,
      processedDocumentsCount: processedDocs,
      failedDocumentsCount: failedDocs,
      ledgerVersion: (json['ledger_version'] as num?)?.toInt() ?? 0,
      extractedCount:
          (json['extracted_count'] as num?)?.toInt() ?? markersList.length,
      confirmedCount:
          (json['confirmed_count'] as num?)?.toInt() ?? confirmedList.length,
      requiresVerificationCount:
          (json['requires_verification_count'] as num?)?.toInt() ??
              unconfirmedList.length,
      documentMetadata: json['document_metadata'] != null
          ? VisionOcrDocumentMetadata.fromJson(Map<String, dynamic>.from(json['document_metadata'] as Map))
          : null,
      markers: markersList,
      confirmedMarkers: confirmedList,
      unconfirmedMarkers: unconfirmedList,
      documents: docsList,
      hasUnreviewedLabChanges: json['has_unreviewed_lab_changes'] != false,
      privacyNotice: json['privacy_notice'] as String?,
    );
  }

  Map<String, dynamic> toJson() => {
    'cycle_id': cycleId,
    if (patientId != null) 'patient_id': patientId,
    if (operationId != null) 'operation_id': operationId,
    if (reportId != null) 'report_id': reportId,
    if (documentFingerprint != null) 'document_fingerprint': documentFingerprint,
    if (operationSignature != null) 'operation_signature': operationSignature,
    if (idempotencyKey != null) 'idempotency_key': idempotencyKey,
    'idempotent_replay': idempotentReplay,
    'is_in_flight': isInFlight,
    'status': status,
    'has_partial_errors': hasPartialErrors,
    'processed_documents_count': processedDocumentsCount,
    'failed_documents_count': failedDocumentsCount,
    'ledger_version': ledgerVersion,
    'extracted_count': extractedCount,
    'confirmed_count': confirmedCount,
    'requires_verification_count': requiresVerificationCount,
    if (documentMetadata != null) 'document_metadata': documentMetadata!.toJson(),
    'markers': markers.map((m) => m.toJson()).toList(),
    'confirmed_markers': confirmedMarkers.map((m) => m.toJson()).toList(),
    'unconfirmed_markers': unconfirmedMarkers.map((m) => m.toJson()).toList(),
    'documents': documents.map((d) => d.toJson()).toList(),
    'has_unreviewed_lab_changes': hasUnreviewedLabChanges,
    if (privacyNotice != null) 'privacy_notice': privacyNotice,
  };
}

/// Represents an uploaded electrocardiogram image file item.
/// Performs client-side binary magic byte sniffing for JPEG, PNG, WEBP, HEIC/HEIF.
class EcgUploadFileItem {
  final String filename;
  final List<int> bytes;
  final String mimeType;

  EcgUploadFileItem({
    required this.filename,
    required this.bytes,
    String? mimeType,
  }) : mimeType = mimeType ?? resolveMimeType(filename, bytes);

  static String resolveMimeType(String filename, List<int> bytes) {
    if (bytes.length >= 3 && bytes[0] == 0xFF && bytes[1] == 0xD8 && bytes[2] == 0xFF) {
      return 'image/jpeg';
    }
    if (bytes.length >= 8 &&
        bytes[0] == 0x89 && bytes[1] == 0x50 && bytes[2] == 0x4E && bytes[3] == 0x47 &&
        bytes[4] == 0x0D && bytes[5] == 0x0A && bytes[6] == 0x1A && bytes[7] == 0x0A) {
      return 'image/png';
    }
    if (bytes.length >= 12 &&
        bytes[0] == 0x52 && bytes[1] == 0x49 && bytes[2] == 0x46 && bytes[3] == 0x46 &&
        bytes[8] == 0x57 && bytes[9] == 0x45 && bytes[10] == 0x42 && bytes[11] == 0x50) {
      return 'image/webp';
    }
    if (bytes.length >= 8 &&
        bytes[4] == 0x66 && bytes[5] == 0x74 && bytes[6] == 0x79 && bytes[7] == 0x70) {
      return 'image/heic';
    }
    final lower = filename.toLowerCase();
    if (lower.endsWith('.png')) return 'image/png';
    if (lower.endsWith('.webp')) return 'image/webp';
    if (lower.endsWith('.heic') || lower.endsWith('.heif')) return 'image/heic';
    return 'image/jpeg';
  }

  static bool isSupportedFormat(String filename, List<int> bytes) {
    final lower = filename.toLowerCase();
    final hasValidExt = lower.endsWith('.jpg') ||
        lower.endsWith('.jpeg') ||
        lower.endsWith('.png') ||
        lower.endsWith('.webp') ||
        lower.endsWith('.heic') ||
        lower.endsWith('.heif');
    if (!hasValidExt) return false;
    if (bytes.isEmpty) return false;
    final mime = resolveMimeType(filename, bytes);
    return mime == 'image/jpeg' ||
        mime == 'image/png' ||
        mime == 'image/webp' ||
        mime == 'image/heic';
  }

  static Future<EcgUploadFileItem> fromXFile(XFile file) async {
    final fileBytes = await file.readAsBytes();
    return EcgUploadFileItem(
      filename: file.name.isNotEmpty
          ? file.name
          : (file.path.isNotEmpty ? file.path.split(RegExp(r'[\\/]')).last : 'ecg_strip.jpg'),
      bytes: fileBytes,
    );
  }
}

/// Safe client-facing confirmation of electrocardiogram Vision processing.
/// Matches server `EcgVisionIntakeClientResponse` schema (C2-D3.1):
/// Never exposes raw Gemini JSON, internal agent reasoning, or raw tracing images.
class EcgVisionIntakeClientResponse {
  final String cycleId;
  final String? patientId;
  final String? reportId;
  final String status;
  final int intakeVersion;
  final String recordingType;
  final String recordingQuality;
  final String createdAtUtc;
  final String? imageHash;
  final String? idempotencyKey;
  final bool idempotentReplay;
  final bool isInFlight;
  final bool primaryConsiliumConcluded;
  final int? telemetryEcgAttemptsUsed;
  final int? telemetryEcgAttemptsMax;
  final int? telemetryEcgAttemptsRemaining;
  final String privacyNotice;

  const EcgVisionIntakeClientResponse({
    required this.cycleId,
    this.patientId,
    this.reportId,
    this.status = 'processed',
    required this.intakeVersion,
    required this.recordingType,
    required this.recordingQuality,
    required this.createdAtUtc,
    this.imageHash,
    this.idempotencyKey,
    this.idempotentReplay = false,
    this.isInFlight = false,
    this.primaryConsiliumConcluded = false,
    this.telemetryEcgAttemptsUsed,
    this.telemetryEcgAttemptsMax,
    this.telemetryEcgAttemptsRemaining,
    required this.privacyNotice,
  });

  factory EcgVisionIntakeClientResponse.fromJson(Map<String, dynamic> json) {
    return EcgVisionIntakeClientResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      patientId: json['patient_id'] as String?,
      reportId: json['report_id'] as String?,
      status: json['status'] as String? ?? 'processed',
      intakeVersion: (json['intake_version'] as num?)?.toInt() ?? 1,
      recordingType: json['recording_type'] as String? ?? 'unknown',
      recordingQuality: json['recording_quality'] as String? ?? 'moderate',
      createdAtUtc: json['created_at_utc'] as String? ?? '',
      imageHash: json['image_hash'] as String?,
      idempotencyKey: json['idempotency_key'] as String?,
      idempotentReplay: json['idempotent_replay'] == true,
      isInFlight: json['is_in_flight'] == true,
      primaryConsiliumConcluded: json['primary_consilium_concluded'] == true,
      telemetryEcgAttemptsUsed:
          (json['telemetry_ecg_attempts_used'] as num?)?.toInt(),
      telemetryEcgAttemptsMax:
          (json['telemetry_ecg_attempts_max'] as num?)?.toInt(),
      telemetryEcgAttemptsRemaining:
          (json['telemetry_ecg_attempts_remaining'] as num?)?.toInt(),
      privacyNotice: json['privacy_notice'] as String? ?? '',
    );
  }

  Map<String, dynamic> toJson() => {
    'cycle_id': cycleId,
    if (patientId != null) 'patient_id': patientId,
    if (reportId != null) 'report_id': reportId,
    'status': status,
    'intake_version': intakeVersion,
    'recording_type': recordingType,
    'recording_quality': recordingQuality,
    'created_at_utc': createdAtUtc,
    if (imageHash != null) 'image_hash': imageHash,
    if (idempotencyKey != null) 'idempotency_key': idempotencyKey,
    'idempotent_replay': idempotentReplay,
    'is_in_flight': isInFlight,
    'primary_consilium_concluded': primaryConsiliumConcluded,
    if (telemetryEcgAttemptsUsed != null)
      'telemetry_ecg_attempts_used': telemetryEcgAttemptsUsed,
    if (telemetryEcgAttemptsMax != null)
      'telemetry_ecg_attempts_max': telemetryEcgAttemptsMax,
    if (telemetryEcgAttemptsRemaining != null)
      'telemetry_ecg_attempts_remaining': telemetryEcgAttemptsRemaining,
    'privacy_notice': privacyNotice,
  };

  bool get isUnreadable => recordingQuality.toLowerCase() == 'unreadable';
  bool get isPoorQuality => recordingQuality.toLowerCase() == 'poor';
  bool get isGoodOrModerate => !isUnreadable && !isPoorQuality;
  bool get requiresVerification => isUnreadable || isPoorQuality;

  String get recordingTypeDisplay {
    switch (recordingType.toLowerCase()) {
      case 'single_lead_smartwatch':
        return 'Smartwatch (Single Lead)';
      case 'standard_12_lead':
        return '12-Lead Diagnostic ECG';
      case 'other_multichannel':
        return 'Multi-channel ECG';
      default:
        return 'Electrocardiogram';
    }
  }

  String get qualityDisplay {
    switch (recordingQuality.toLowerCase()) {
      case 'good':
        return 'Good';
      case 'moderate':
        return 'Moderate';
      case 'poor':
        return 'Poor / Artifacts';
      case 'unreadable':
        return 'Unreadable';
      default:
        return recordingQuality;
    }
  }
}

/// Represents an historical ECG record in Vault persistence.
class EcgRecordEntry {
  final int version;
  final String? reportId;
  final String? imageHash;
  final String? idempotencyKey;
  final String recordingType;
  final String recordingQuality;
  final String createdAtUtc;
  final String? recordDate;
  final String? localFilename;
  final String status;

  const EcgRecordEntry({
    required this.version,
    this.reportId,
    this.imageHash,
    this.idempotencyKey,
    required this.recordingType,
    required this.recordingQuality,
    required this.createdAtUtc,
    this.recordDate,
    this.localFilename,
    this.status = 'processed',
  });

  factory EcgRecordEntry.fromResponse(
    EcgVisionIntakeClientResponse response, {
    String? recordDate,
    String? localFilename,
  }) =>
      EcgRecordEntry(
        version: response.intakeVersion,
        reportId: response.reportId,
        imageHash: response.imageHash,
        idempotencyKey: response.idempotencyKey,
        recordingType: response.recordingType,
        recordingQuality: response.recordingQuality,
        createdAtUtc: response.createdAtUtc,
        recordDate: recordDate,
        localFilename: localFilename,
        status: response.status,
      );

  factory EcgRecordEntry.fromJson(Map<String, dynamic> json) => EcgRecordEntry(
    version: (json['version'] as num?)?.toInt() ?? 1,
    reportId: json['report_id'] as String?,
    imageHash: json['image_hash'] as String?,
    idempotencyKey: json['idempotency_key'] as String?,
    recordingType: json['recording_type'] as String? ?? 'unknown',
    recordingQuality: json['recording_quality'] as String? ?? 'moderate',
    createdAtUtc: json['created_at_utc'] as String? ?? '',
    recordDate: json['record_date'] as String?,
    localFilename: json['local_filename'] as String?,
    status: json['status'] as String? ?? 'processed',
  );

  Map<String, dynamic> toJson() => {
    'version': version,
    if (reportId != null) 'report_id': reportId,
    if (imageHash != null) 'image_hash': imageHash,
    if (idempotencyKey != null) 'idempotency_key': idempotencyKey,
    'recording_type': recordingType,
    'recording_quality': recordingQuality,
    'created_at_utc': createdAtUtc,
    if (recordDate != null) 'record_date': recordDate,
    if (localFilename != null) 'local_filename': localFilename,
    'status': status,
  };
}

/// Client-safe summary item representing an observation document for doctor.
/// Matches backend ClientReferralDocumentItem schema.
@immutable
class ClientReferralDocumentItem {
  final String reportId;
  final String cycleId;
  final String? sprintId;
  final String referralId;
  final String createdAtUtc;
  final String reportDate;
  final String title;
  final List<String> availableFormats;
  final String summary;
  final String urgency;
  final List<String> targetSpecialties;
  final String cycleStatus;
  final int documentVersion;

  const ClientReferralDocumentItem({
    required this.reportId,
    required this.cycleId,
    this.sprintId,
    required this.referralId,
    required this.createdAtUtc,
    required this.reportDate,
    required this.title,
    this.availableFormats = const ['pdf', 'docx', 'md'],
    required this.summary,
    this.urgency = 'routine',
    this.targetSpecialties = const [],
    this.cycleStatus = 'active',
    this.documentVersion = 1,
  });

  factory ClientReferralDocumentItem.fromJson(Map<String, dynamic> json) {
    return ClientReferralDocumentItem(
      reportId: json['report_id'] as String? ?? '',
      cycleId: json['cycle_id'] as String? ?? '',
      sprintId: json['sprint_id'] as String?,
      referralId: json['referral_id'] as String? ?? '',
      createdAtUtc: json['created_at_utc'] as String? ?? '',
      reportDate: json['report_date'] as String? ?? '',
      title: json['title'] as String? ?? 'Aegis Health Observation Summary',
      availableFormats: (json['available_formats'] as List<dynamic>?)
              ?.map((e) => e.toString())
              .toList() ??
          const ['pdf', 'docx', 'md'],
      summary: json['summary'] as String? ?? '',
      urgency: json['urgency'] as String? ?? 'routine',
      targetSpecialties: (json['target_specialties'] as List<dynamic>?)
              ?.map((e) => e.toString())
              .toList() ??
          const [],
      cycleStatus: json['cycle_status'] as String? ?? 'active',
      documentVersion: (json['document_version'] as num?)?.toInt() ?? 1,
    );
  }

  Map<String, dynamic> toJson() => {
    'report_id': reportId,
    'cycle_id': cycleId,
    if (sprintId != null) 'sprint_id': sprintId,
    'referral_id': referralId,
    'created_at_utc': createdAtUtc,
    'report_date': reportDate,
    'title': title,
    'available_formats': availableFormats,
    'summary': summary,
    'urgency': urgency,
    'target_specialties': targetSpecialties,
    'cycle_status': cycleStatus,
    'document_version': documentVersion,
  };
}

/// List of all doctor observation documents across patient's medical cycles.
/// Matches backend ClientReferralDocumentListResponse schema.
@immutable
class ClientReferralDocumentListResponse {
  final String patientId;
  final int totalCount;
  final List<ClientReferralDocumentItem> documents;

  const ClientReferralDocumentListResponse({
    required this.patientId,
    required this.totalCount,
    this.documents = const [],
  });

  factory ClientReferralDocumentListResponse.fromJson(Map<String, dynamic> json) {
    return ClientReferralDocumentListResponse(
      patientId: json['patient_id'] as String? ?? '',
      totalCount: (json['total_count'] as num?)?.toInt() ?? 0,
      documents: (json['documents'] as List<dynamic>?)
              ?.map((e) => ClientReferralDocumentItem.fromJson(Map<String, dynamic>.from(e as Map)))
              .toList() ??
          const [],
    );
  }

  Map<String, dynamic> toJson() => {
    'patient_id': patientId,
    'total_count': totalCount,
    'documents': documents.map((d) => d.toJson()).toList(),
  };
}

/// Structured clinical observation section for mobile Safe UI display.
/// Matches backend ClientReferralDocumentSection schema.
@immutable
class ClientReferralDocumentSection {
  final int sectionNumber;
  final String sectionTitle;
  final dynamic content;
  final bool isBulletList;

  const ClientReferralDocumentSection({
    required this.sectionNumber,
    required this.sectionTitle,
    required this.content,
    this.isBulletList = false,
  });

  List<String> get bulletItems {
    if (content is List) {
      return (content as List).map((e) => e.toString()).toList();
    }
    if (content is String && (content as String).isNotEmpty) {
      return [content as String];
    }
    return const [];
  }

  String get asPlainText {
    if (content is List) {
      return (content as List).map((e) => '• $e').join('\n');
    }
    return content?.toString() ?? '';
  }

  factory ClientReferralDocumentSection.fromJson(Map<String, dynamic> json) {
    return ClientReferralDocumentSection(
      sectionNumber: (json['section_number'] as num?)?.toInt() ?? 1,
      sectionTitle: json['section_title'] as String? ?? '',
      content: json['content'],
      isBulletList: json['is_bullet_list'] == true,
    );
  }

  Map<String, dynamic> toJson() => {
    'section_number': sectionNumber,
    'section_title': sectionTitle,
    'content': content,
    'is_bullet_list': isBulletList,
  };
}

/// Complete client-safe structured view of doctor document for mobile Safe.
/// Matches backend ClientReferralDocumentDetailResponse schema.
@immutable
class ClientReferralDocumentDetailResponse {
  final String reportId;
  final String cycleId;
  final String? sprintId;
  final String referralId;
  final String createdAtUtc;
  final String reportDate;
  final String title;
  final String urgency;
  final List<String> targetSpecialties;
  final String informationalDisclaimer;
  final String executiveSummary;
  final List<ClientReferralDocumentSection> sections;
  final String renderedMarkdown;
  final List<String> availableFormats;
  final String cycleStatus;
  final int documentVersion;

  const ClientReferralDocumentDetailResponse({
    required this.reportId,
    required this.cycleId,
    this.sprintId,
    required this.referralId,
    required this.createdAtUtc,
    required this.reportDate,
    required this.title,
    this.urgency = 'routine',
    this.targetSpecialties = const [],
    required this.informationalDisclaimer,
    required this.executiveSummary,
    this.sections = const [],
    required this.renderedMarkdown,
    this.availableFormats = const ['pdf', 'docx', 'md'],
    this.cycleStatus = 'active',
    this.documentVersion = 1,
  });

  factory ClientReferralDocumentDetailResponse.fromJson(Map<String, dynamic> json) {
    return ClientReferralDocumentDetailResponse(
      reportId: json['report_id'] as String? ?? '',
      cycleId: json['cycle_id'] as String? ?? '',
      sprintId: json['sprint_id'] as String?,
      referralId: json['referral_id'] as String? ?? '',
      createdAtUtc: json['created_at_utc'] as String? ?? '',
      reportDate: json['report_date'] as String? ?? '',
      title: json['title'] as String? ?? 'Aegis Health Observation Summary',
      urgency: json['urgency'] as String? ?? 'routine',
      targetSpecialties: (json['target_specialties'] as List<dynamic>?)
              ?.map((e) => e.toString())
              .toList() ??
          const [],
      informationalDisclaimer: json['informational_disclaimer'] as String? ?? '',
      executiveSummary: json['executive_summary'] as String? ?? '',
      sections: (json['sections'] as List<dynamic>?)
              ?.map((e) => ClientReferralDocumentSection.fromJson(Map<String, dynamic>.from(e as Map)))
              .toList() ??
          const [],
      renderedMarkdown: json['rendered_markdown'] as String? ?? '',
      availableFormats: (json['available_formats'] as List<dynamic>?)
              ?.map((e) => e.toString())
              .toList() ??
          const ['pdf', 'docx', 'md'],
      cycleStatus: json['cycle_status'] as String? ?? 'active',
      documentVersion: (json['document_version'] as num?)?.toInt() ?? 1,
    );
  }

  Map<String, dynamic> toJson() => {
    'report_id': reportId,
    'cycle_id': cycleId,
    if (sprintId != null) 'sprint_id': sprintId,
    'referral_id': referralId,
    'created_at_utc': createdAtUtc,
    'report_date': reportDate,
    'title': title,
    'urgency': urgency,
    'target_specialties': targetSpecialties,
    'informational_disclaimer': informationalDisclaimer,
    'executive_summary': executiveSummary,
    'sections': sections.map((s) => s.toJson()).toList(),
    'rendered_markdown': renderedMarkdown,
    'available_formats': availableFormats,
    'cycle_status': cycleStatus,
    'document_version': documentVersion,
  };
}

/// ============================================================================
/// STAGE 8B: NEO REASSESSMENT API MODELS
/// ============================================================================

/// Response from `POST /api/v1/cycles/start-neo-reassessment`.
class StartNeoReassessmentResponse {
  final String patientId;
  final String cycleId;
  final String previousCycleId;
  final String status;
  final String reassessmentStatus;
  final bool isPendingReassessment;
  final int draftVersion;
  final Map<String, dynamic> prefilledAnswers;
  final String? prefillSourceCycleId;
  final String prefillStatus;
  final bool hasPrefilledAnswers;
  final bool returningBannerDismissed;
  final String createdAtUtc;
  final String message;

  const StartNeoReassessmentResponse({
    required this.patientId,
    required this.cycleId,
    required this.previousCycleId,
    required this.status,
    required this.reassessmentStatus,
    required this.isPendingReassessment,
    this.draftVersion = 0,
    this.prefilledAnswers = const {},
    this.prefillSourceCycleId,
    this.prefillStatus = 'empty_source',
    this.hasPrefilledAnswers = false,
    this.returningBannerDismissed = false,
    required this.createdAtUtc,
    required this.message,
  });

  factory StartNeoReassessmentResponse.fromJson(Map<String, dynamic> json) {
    final rawPrefilled = json['prefilled_answers'];
    final Map<String, dynamic> parsedPrefilled = rawPrefilled is Map
        ? Map<String, dynamic>.from(rawPrefilled)
        : const <String, dynamic>{};
    return StartNeoReassessmentResponse(
      patientId: json['patient_id'] as String? ?? '',
      cycleId: json['cycle_id'] as String? ?? '',
      previousCycleId: json['previous_cycle_id'] as String? ?? '',
      status: json['status'] as String? ?? 'pending_reassessment',
      reassessmentStatus: json['reassessment_status'] as String? ?? 'pending_reassessment',
      isPendingReassessment: json['is_pending_reassessment'] as bool? ?? true,
      draftVersion: (json['draft_version'] as num?)?.toInt() ?? 0,
      prefilledAnswers: parsedPrefilled,
      prefillSourceCycleId: json['prefill_source_cycle_id'] as String?,
      prefillStatus: json['prefill_status'] as String? ??
          (parsedPrefilled.isNotEmpty ? 'prefilled' : 'empty_source'),
      hasPrefilledAnswers: json['has_prefilled_answers'] as bool? ??
          parsedPrefilled.keys.any(
            (k) => k != 'anamnesis_last_page' && k != 'age_confirmation',
          ),
      returningBannerDismissed:
          json['returning_banner_dismissed'] as bool? ?? false,
      createdAtUtc: json['created_at_utc'] as String? ?? '',
      message: json['message'] as String? ?? '',
    );
  }

  Map<String, dynamic> toJson() => {
    'patient_id': patientId,
    'cycle_id': cycleId,
    'previous_cycle_id': previousCycleId,
    'status': status,
    'reassessment_status': reassessmentStatus,
    'is_pending_reassessment': isPendingReassessment,
    'draft_version': draftVersion,
    'prefilled_answers': prefilledAnswers,
    'prefill_source_cycle_id': prefillSourceCycleId,
    'prefill_status': prefillStatus,
    'has_prefilled_answers': hasPrefilledAnswers,
    'returning_banner_dismissed': returningBannerDismissed,
    'created_at_utc': createdAtUtc,
    'message': message,
  };
}

/// Request payload for `POST /api/v1/client/cascade/activate-neo`.
class NeoActivationRequest {
  final String? cycleId;

  const NeoActivationRequest({this.cycleId});

  Map<String, dynamic> toJson() => {
    if (cycleId != null) 'cycle_id': cycleId,
  };
}

/// Authoritative response from `POST /api/v1/client/cascade/activate-neo`.
class NeoActivationResponse {
  final bool success;
  final String cycleId;
  final String status;
  final String activatedAtUtc;
  final int strategyVersion;
  final String scheduleAnchorT0Utc;
  final String nextWeeklyConsiliumDueUtc;
  final bool postPrimaryInitEnqueued;
  final bool isIdempotentReplay;

  const NeoActivationResponse({
    required this.success,
    required this.cycleId,
    required this.status,
    required this.activatedAtUtc,
    required this.strategyVersion,
    required this.scheduleAnchorT0Utc,
    required this.nextWeeklyConsiliumDueUtc,
    required this.postPrimaryInitEnqueued,
    required this.isIdempotentReplay,
  });

  factory NeoActivationResponse.fromJson(Map<String, dynamic> json) {
    return NeoActivationResponse(
      success: json['success'] as bool? ?? true,
      cycleId: json['cycle_id'] as String? ?? '',
      status: json['status'] as String? ?? 'active',
      activatedAtUtc: json['activated_at_utc'] as String? ?? '',
      strategyVersion: (json['strategy_version'] as num?)?.toInt() ?? 1,
      scheduleAnchorT0Utc: json['schedule_anchor_t0_utc'] as String? ?? '',
      nextWeeklyConsiliumDueUtc: json['next_weekly_consilium_due_utc'] as String? ?? '',
      postPrimaryInitEnqueued: json['post_primary_init_enqueued'] as bool? ?? true,
      isIdempotentReplay: json['is_idempotent_replay'] as bool? ?? false,
    );
  }

  Map<String, dynamic> toJson() => {
    'success': success,
    'cycle_id': cycleId,
    'status': status,
    'activated_at_utc': activatedAtUtc,
    'strategy_version': strategyVersion,
    'schedule_anchor_t0_utc': scheduleAnchorT0Utc,
    'next_weekly_consilium_due_utc': nextWeeklyConsiliumDueUtc,
    'post_primary_init_enqueued': postPrimaryInitEnqueued,
    'is_idempotent_replay': isIdempotentReplay,
  };
}

/// Request payload for `PUT /api/v1/client/anamnesis/draft`.
@immutable
class AnamnesisDraftPutRequest {
  final Map<String, dynamic> answers;
  final int lastCompletedCard;
  final int clientSequence;
  final String? payloadHash;
  final int? expectedVersion;

  const AnamnesisDraftPutRequest({
    required this.answers,
    required this.lastCompletedCard,
    required this.clientSequence,
    this.payloadHash,
    this.expectedVersion,
  });

  Map<String, dynamic> toJson() => {
    'answers': answers,
    'last_completed_card': lastCompletedCard,
    'client_sequence': clientSequence,
    if (payloadHash != null) 'payload_hash': payloadHash,
    if (expectedVersion != null) 'expected_version': expectedVersion,
  };
}

/// Response from `GET` / `PUT /api/v1/client/anamnesis/draft`.
@immutable
class AnamnesisDraftResponse {
  final bool exists;
  final int draftVersion;
  final int clientSequence;
  final int lastCompletedCard;
  final String? payloadHash;
  final bool applied;
  final bool staleIgnored;
  final bool isFinalized;
  final Map<String, dynamic> answers;
  final String? updatedAtUtc;
  final String? cycleId;
  final bool isReturningCycle;
  final String? prefilledFromCycleId;
  final bool returningBannerDismissed;
  final bool hasPrefilledAnswers;

  const AnamnesisDraftResponse({
    required this.exists,
    this.draftVersion = 0,
    this.clientSequence = 0,
    this.lastCompletedCard = 0,
    this.payloadHash,
    this.applied = true,
    this.staleIgnored = false,
    this.isFinalized = false,
    this.answers = const {},
    this.updatedAtUtc,
    this.cycleId,
    this.isReturningCycle = false,
    this.prefilledFromCycleId,
    this.returningBannerDismissed = false,
    this.hasPrefilledAnswers = false,
  });

  factory AnamnesisDraftResponse.fromJson(Map<String, dynamic> json) {
    final rawAnswers = json['answers'];
    final Map<String, dynamic> parsedAnswers = rawAnswers is Map
        ? Map<String, dynamic>.from(rawAnswers)
        : const <String, dynamic>{};
    return AnamnesisDraftResponse(
      exists: json['exists'] == true,
      draftVersion: (json['draft_version'] as num?)?.toInt() ?? 0,
      clientSequence: (json['client_sequence'] as num?)?.toInt() ?? 0,
      lastCompletedCard: (json['last_completed_card'] as num?)?.toInt() ?? 0,
      payloadHash: json['payload_hash'] as String?,
      applied: json['applied'] != false,
      staleIgnored: json['stale_ignored'] == true,
      isFinalized: json['is_finalized'] == true,
      answers: parsedAnswers,
      updatedAtUtc: json['updated_at_utc'] as String?,
      cycleId: json['cycle_id'] as String?,
      isReturningCycle: json['is_returning_cycle'] == true,
      prefilledFromCycleId: json['prefilled_from_cycle_id'] as String?,
      returningBannerDismissed: json['returning_banner_dismissed'] == true,
      hasPrefilledAnswers: json['has_prefilled_answers'] == true ||
          parsedAnswers.keys.any(
            (k) => k != 'anamnesis_last_page' && k != 'age_confirmation',
          ),
    );
  }
}

/// Structured HTTP 409 exception thrown when server draft conflicts with local draft
/// or when M1 has already finalized the active cycle's anamnesis.
class AnamnesisDraftConflictException extends AegisConflictException {
  final String reason;
  final int serverDraftVersion;
  final int serverClientSequence;
  final int serverLastCompletedCard;
  final String serverPayloadHash;
  final bool isFinalized;
  final Map<String, dynamic> serverAnswers;
  final String? updatedAtUtc;

  const AnamnesisDraftConflictException(
    super.message, {
    super.statusCode = 409,
    super.responseBody,
    required this.reason,
    required this.serverDraftVersion,
    required this.serverClientSequence,
    required this.serverLastCompletedCard,
    required this.serverPayloadHash,
    required this.isFinalized,
    required this.serverAnswers,
    this.updatedAtUtc,
  });
}

/// Client-safe scheduling & pending OCR status returned by
/// `GET /api/v1/client/cascade/labs/scheduling-status` (including C2-D3.2 operation-level recovery).
class LabSchedulingStatusResponse {
  final String cycleId;
  final String? patientId;
  final bool hasPendingTask;
  final bool isReadyForRevision;
  final String? debounceUntilUtc;
  final String? cooldownUntilUtc;
  final String? effectiveReadyAtUtc;
  final bool hasPendingOcr;
  final int accumulatedChangesCount;
  final int unreadDocumentsCount;
  final String evaluationStatus;
  final String readinessReason;
  final bool isLabOcrInFlight;
  final String? inFlightLabOcrOperationId;
  final String? inFlightLabOcrDocumentFingerprint;
  final String? inFlightLabOcrIdempotencyKey;
  final String? labOcrLeaseExpiresAtUtc;
  final String? latestOcrOperationId;
  final String? latestOcrReportId;
  final String? latestOcrDocumentFingerprint;
  final String? latestOcrOperationSignature;
  final String? latestOcrIdempotencyKey;
  final String? latestOcrStatus;
  final bool latestOcrHasPartialErrors;
  final int latestOcrExtractedCount;
  final int latestOcrConfirmedCount;
  final int latestOcrRequiresVerificationCount;
  final VisionOcrDocumentMetadata? latestOcrDocumentMetadata;
  final List<VisionOcrMarkerItem> latestOcrConfirmedMarkers;
  final List<VisionOcrMarkerItem> latestOcrUnconfirmedMarkers;
  final List<VisionOcrMarkerItem> latestOcrMarkers;
  final bool matchedOcrOperationFound;
  final List<LabDocumentStatusSummary> documents;

  const LabSchedulingStatusResponse({
    required this.cycleId,
    this.patientId,
    required this.hasPendingTask,
    required this.isReadyForRevision,
    this.debounceUntilUtc,
    this.cooldownUntilUtc,
    this.effectiveReadyAtUtc,
    required this.hasPendingOcr,
    required this.accumulatedChangesCount,
    required this.unreadDocumentsCount,
    required this.evaluationStatus,
    required this.readinessReason,
    this.isLabOcrInFlight = false,
    this.inFlightLabOcrOperationId,
    this.inFlightLabOcrDocumentFingerprint,
    this.inFlightLabOcrIdempotencyKey,
    this.labOcrLeaseExpiresAtUtc,
    this.latestOcrOperationId,
    this.latestOcrReportId,
    this.latestOcrDocumentFingerprint,
    this.latestOcrOperationSignature,
    this.latestOcrIdempotencyKey,
    this.latestOcrStatus,
    this.latestOcrHasPartialErrors = false,
    this.latestOcrExtractedCount = 0,
    this.latestOcrConfirmedCount = 0,
    this.latestOcrRequiresVerificationCount = 0,
    this.latestOcrDocumentMetadata,
    this.latestOcrConfirmedMarkers = const [],
    this.latestOcrUnconfirmedMarkers = const [],
    this.latestOcrMarkers = const [],
    this.matchedOcrOperationFound = false,
    this.documents = const [],
  });

  factory LabSchedulingStatusResponse.fromJson(Map<String, dynamic> json) {
    List<VisionOcrMarkerItem> parseMarkerList(dynamic raw) {
      if (raw is! List) return const [];
      return raw
          .whereType<Map>()
          .map((m) => VisionOcrMarkerItem.fromJson(Map<String, dynamic>.from(m)))
          .toList();
    }

    final docsList = <LabDocumentStatusSummary>[];
    if (json['documents'] is List) {
      for (final item in json['documents'] as List) {
        if (item is Map) {
          docsList.add(
            LabDocumentStatusSummary.fromJson(Map<String, dynamic>.from(item)),
          );
        }
      }
    }

    final confirmedOcr = parseMarkerList(json['latest_ocr_confirmed_markers']);
    final unconfirmedOcr = parseMarkerList(json['latest_ocr_unconfirmed_markers']);
    final allOcrMarkers = parseMarkerList(json['latest_ocr_markers']);

    return LabSchedulingStatusResponse(
      cycleId: (json['cycle_id'] ?? '').toString(),
      patientId: json['patient_id']?.toString(),
      hasPendingTask: json['has_pending_task'] == true,
      isReadyForRevision: json['is_ready_for_revision'] == true,
      debounceUntilUtc: json['debounce_until_utc']?.toString(),
      cooldownUntilUtc: json['cooldown_until_utc']?.toString(),
      effectiveReadyAtUtc: json['effective_ready_at_utc']?.toString(),
      hasPendingOcr: json['has_pending_ocr'] == true ||
          json['is_lab_ocr_in_flight'] == true,
      accumulatedChangesCount:
          (json['accumulated_changes_count'] as num?)?.toInt() ?? 0,
      unreadDocumentsCount:
          (json['unread_documents_count'] as num?)?.toInt() ?? 0,
      evaluationStatus: (json['evaluation_status'] ?? '').toString(),
      readinessReason: (json['readiness_reason'] ?? '').toString(),
      isLabOcrInFlight: json['is_lab_ocr_in_flight'] == true,
      inFlightLabOcrOperationId:
          json['in_flight_lab_ocr_operation_id']?.toString(),
      inFlightLabOcrDocumentFingerprint:
          json['in_flight_lab_ocr_document_fingerprint']?.toString(),
      inFlightLabOcrIdempotencyKey:
          json['in_flight_lab_ocr_idempotency_key']?.toString(),
      labOcrLeaseExpiresAtUtc:
          json['lab_ocr_lease_expires_at_utc']?.toString(),
      latestOcrOperationId: json['latest_ocr_operation_id']?.toString(),
      latestOcrReportId: json['latest_ocr_report_id']?.toString(),
      latestOcrDocumentFingerprint:
          json['latest_ocr_document_fingerprint']?.toString(),
      latestOcrOperationSignature:
          json['latest_ocr_operation_signature']?.toString(),
      latestOcrIdempotencyKey:
          json['latest_ocr_idempotency_key']?.toString(),
      latestOcrStatus: json['latest_ocr_status']?.toString(),
      latestOcrHasPartialErrors: json['latest_ocr_has_partial_errors'] == true,
      latestOcrExtractedCount:
          (json['latest_ocr_extracted_count'] as num?)?.toInt() ??
              allOcrMarkers.length,
      latestOcrConfirmedCount:
          (json['latest_ocr_confirmed_count'] as num?)?.toInt() ??
              confirmedOcr.length,
      latestOcrRequiresVerificationCount:
          (json['latest_ocr_requires_verification_count'] as num?)?.toInt() ??
              unconfirmedOcr.length,
      latestOcrDocumentMetadata: json['latest_ocr_document_metadata'] is Map
          ? VisionOcrDocumentMetadata.fromJson(
              Map<String, dynamic>.from(
                json['latest_ocr_document_metadata'] as Map,
              ),
            )
          : null,
      latestOcrConfirmedMarkers: confirmedOcr,
      latestOcrUnconfirmedMarkers: unconfirmedOcr,
      latestOcrMarkers: allOcrMarkers,
      matchedOcrOperationFound: json['matched_ocr_operation_found'] == true,
      documents: docsList,
    );
  }
}
