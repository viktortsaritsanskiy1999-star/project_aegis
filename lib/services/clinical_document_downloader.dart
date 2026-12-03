import 'dart:io';
import 'package:file_picker/file_picker.dart';
import 'package:flutter/services.dart';
import 'package:path/path.dart' as p;

/// Result of saving an exported clinical document (PDF/DOCX) to device storage.
class ClinicalDocumentSaveResult {
  final String fileName;
  final String location;
  final String? uri;
  final int byteLength;

  const ClinicalDocumentSaveResult({
    required this.fileName,
    required this.location,
    this.uri,
    required this.byteLength,
  });
}

/// Optional test/platform override for saving exported clinical document bytes.
typedef ClinicalDocumentSaveOverride = Future<ClinicalDocumentSaveResult?> Function({
  required String fileName,
  required String mimeType,
  required Uint8List bytes,
});

/// Saves real exported clinical PDF/DOCX documents from Backend to native storage.
///
/// - On Android (API 29+, including Android 10-16 / Galaxy S24+): uses Android
///   `MediaStore.Downloads` via native `MethodChannel('com.hai.aegis/downloads')`
///   to write directly into the system `Downloads/AEGIS/` directory with zero
///   legacy storage permission prompts and full visibility in system file managers.
/// - On Desktop / non-Android: uses `FilePicker.platform.saveFile` and writes
///   bytes safely to the returned filesystem path.
/// - Validates non-empty payload and `%PDF-` header magic bytes for PDF exports
///   so an HTML/JSON error payload is never falsely saved as a valid PDF.
class ClinicalDocumentDownloader {
  static const MethodChannel _downloadsChannel = MethodChannel(
    'com.hai.aegis/downloads',
  );

  static String mimeTypeForFormat(String format) {
    switch (format.trim().toLowerCase()) {
      case 'pdf':
        return 'application/pdf';
      case 'docx':
        return 'application/vnd.openxmlformats-officedocument.wordprocessingml.document';
      case 'md':
        return 'text/markdown';
      default:
        return 'application/octet-stream';
    }
  }

  /// Validates that [bytes] is a real non-empty document matching [format].
  static void validateExportBytes(Uint8List bytes, {required String format}) {
    if (bytes.isEmpty) {
      throw const FormatException('Downloaded document is empty.');
    }
    final cleanFormat = format.trim().toLowerCase();
    if (cleanFormat == 'pdf') {
      // Standard PDF magic bytes: "%PDF-"
      final bool hasPdfHeader =
          bytes.length >= 5 &&
          bytes[0] == 0x25 &&
          bytes[1] == 0x50 &&
          bytes[2] == 0x44 &&
          bytes[3] == 0x46 &&
          bytes[4] == 0x2D;
      if (!hasPdfHeader) {
        throw const FormatException(
          'Server response is not a valid PDF document.',
        );
      }
    }
  }

  /// Sanitizes a suggested filename to prevent path traversal or invalid chars.
  static String sanitizeFileName(String rawName, {required String format}) {
    final cleanFormat = format.trim().toLowerCase();
    final base = rawName.trim().replaceAll(RegExp(r'[^a-zA-Z0-9._-]'), '_');
    final nonEmpty = base.isEmpty ? 'aegis_clinical_document' : base;
    if (cleanFormat.isNotEmpty &&
        !nonEmpty.toLowerCase().endsWith('.$cleanFormat')) {
      return '$nonEmpty.$cleanFormat';
    }
    return nonEmpty;
  }

  /// Saves [bytes] to the user's device storage.
  /// Returns `null` only if the user explicitly cancelled a desktop Save dialog.
  static Future<ClinicalDocumentSaveResult?> saveDocument({
    required Uint8List bytes,
    required String fileName,
    String format = 'pdf',
    ClinicalDocumentSaveOverride? customSaver,
  }) async {
    validateExportBytes(bytes, format: format);
    final sanitizedName = sanitizeFileName(fileName, format: format);
    final mimeType = mimeTypeForFormat(format);

    if (customSaver != null) {
      return customSaver(
        fileName: sanitizedName,
        mimeType: mimeType,
        bytes: bytes,
      );
    }

    if (Platform.isAndroid) {
      final rawResult = await _downloadsChannel.invokeMethod<dynamic>(
        'saveToDownloads',
        <String, dynamic>{
          'fileName': sanitizedName,
          'mimeType': mimeType,
          'bytes': bytes,
        },
      );
      if (rawResult is Map) {
        final savedName =
            rawResult['displayName']?.toString().trim().isNotEmpty == true
                ? rawResult['displayName'].toString().trim()
                : sanitizedName;
        final location =
            rawResult['location']?.toString().trim().isNotEmpty == true
                ? rawResult['location'].toString().trim()
                : 'Downloads/AEGIS/$savedName';
        final uri = rawResult['uri']?.toString().trim();
        return ClinicalDocumentSaveResult(
          fileName: savedName,
          location: location,
          uri: (uri != null && uri.isNotEmpty) ? uri : null,
          byteLength: bytes.length,
        );
      }
      throw PlatformException(
        code: 'DOWNLOAD_SAVE_FAILED',
        message: 'Android MediaStore did not confirm file save.',
      );
    }

    // Desktop / non-Android fallback via system save dialog
    final cleanFormat = format.trim().toLowerCase();
    final savePath = await FilePicker.platform.saveFile(
      dialogTitle: 'Save Clinical Document (${cleanFormat.toUpperCase()})',
      fileName: sanitizedName,
      type: FileType.custom,
      allowedExtensions: <String>[cleanFormat],
      bytes: bytes,
    );
    if (savePath == null || savePath.trim().isEmpty) {
      return null;
    }

    // Guard against SAF content:// URIs returned on platforms where bytes were already written.
    if (!savePath.startsWith('content://')) {
      final file = File(savePath);
      await file.writeAsBytes(bytes, flush: true);
    }

    return ClinicalDocumentSaveResult(
      fileName: p.basename(savePath),
      location: savePath,
      uri: savePath.startsWith('content://') ? savePath : null,
      byteLength: bytes.length,
    );
  }
}
