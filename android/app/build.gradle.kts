plugins {
    id("com.android.application")
    id("kotlin-android")
    id("kotlin-parcelize")
    // The Flutter Gradle Plugin must be applied after the Android and Kotlin Gradle plugins.
    id("dev.flutter.flutter-gradle-plugin")
}

// NOTIF-01: Apply Google Services plugin for Android FCM when local google-services.json is present
// (excluded from Git via .gitignore; never includes server credentials).
if (file("google-services.json").exists()) {
    apply(plugin = "com.google.gms.google-services")
}

// HR-04 Phase 3: Phone-only Samsung Health Data SDK 1.1.0 production archive (excluded from Git via .gitignore).
// Runtime API >= 29 + ERR_ACCESS_CONTROL (2003) graceful fallback to Health Connect is enforced in Kotlin.
val samsungDataSdkDir = file("libs")
val samsungDataSdkAars = fileTree(samsungDataSdkDir) {
    include("samsung-health-data-api*.aar")
}

val verifySamsungDataSdkPresent by tasks.registering {
    group = "verification"
    description = "Verifies that the Samsung Health Data SDK .aar is present locally in android/app/libs/."
    doLast {
        if (samsungDataSdkAars.files.isEmpty()) {
            throw GradleException(
                "Missing Samsung Health Data SDK AAR in ${samsungDataSdkDir.absolutePath}. " +
                    "Copy samsung-health-data-api-1.1.0.aar into android/app/libs/ " +
                    "(excluded from Git via .gitignore)."
            )
        }
    }
}

tasks.configureEach {
    if (name == "preBuild" || name == "compileDebugKotlin" || name == "compileReleaseKotlin") {
        dependsOn(verifySamsungDataSdkPresent)
    }
}

android {
    namespace = "com.hai.aegis"
    compileSdk = 36
    ndkVersion = flutter.ndkVersion

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = JavaVersion.VERSION_17.toString()
    }

    defaultConfig {
        // TODO: Specify your own unique Application ID (https://developer.android.com/studio/build/application-id.html).
        applicationId = "com.hai.aegis"
        // You can update the following values to match your application needs.
        // For more information, see: https://flutter.dev/to/review-gradle-config.
        minSdk = maxOf(flutter.minSdkVersion, 26)
        targetSdk = flutter.targetSdkVersion
        versionCode = flutter.versionCode
        versionName = flutter.versionName
    }

    buildTypes {
        release {
            // TODO: Add your own signing config for the release build.
            // Signing with the debug keys for now, so `flutter run --release` works.
            signingConfig = signingConfigs.getByName("debug")
        }
    }
}

flutter {
    source = "../.."
}

dependencies {
    implementation("androidx.health.connect:connect-client:1.1.0")
    implementation("androidx.work:work-runtime-ktx:2.10.1")
    implementation("com.google.android.gms:play-services-wearable:19.0.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-play-services:1.8.1")

    // HR-04 Phase 3: Phone-only Samsung Health Data SDK 1.1.0 (strictly READ-ONLY; automatic HC fallback on 2003/unavailable)
    implementation(samsungDataSdkAars)
    implementation("com.google.code.gson:gson:2.13.2")

    // NOTIF-01: Native Android Firebase Cloud Messaging (client runtime only; zero server secrets)
    implementation(platform("com.google.firebase:firebase-bom:33.12.0"))
    implementation("com.google.firebase:firebase-messaging-ktx")

    // JVM unit test dependencies
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
