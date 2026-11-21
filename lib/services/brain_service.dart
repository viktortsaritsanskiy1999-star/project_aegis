import 'package:flutter/foundation.dart';

class BrainService extends ChangeNotifier {
  double _analysisProgress = 0.0;
  double get analysisProgress => _analysisProgress;

  Future<List<String>> identifySystems(String text) async {
    _analysisProgress = 0.3;
    notifyListeners();
    try {
      await Future.delayed(const Duration(seconds: 1));
      List<String> detected = [];
      String lowText = text.toLowerCase();
      if (lowText.contains('stomach') || lowText.contains('diarrhea')) detected.add('gi_tract');
      if (lowText.contains('heart') || lowText.contains('pulse')) detected.add('cvs');
      if (lowText.contains('cough') || lowText.contains('breathe')) detected.add('respiratory');
      if (detected.isEmpty) detected.add('global');
      return detected;
    } catch (e) {
      return ['global'];
    }
  }

  void resetProgress() {
    _analysisProgress = 0.0;
    notifyListeners();
  }
}