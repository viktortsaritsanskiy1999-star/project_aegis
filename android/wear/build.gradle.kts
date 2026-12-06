plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val samsungSensorSdkDir = file("libs")
val samsungSensorSdkAars = fileTree(samsungSensorSdkDir) {
    include("samsung-health-sensor-api*.aar")
}

val verifySamsungSensorSdkPresent by tasks.registering {
    group = "verification"
    description = "Verifies that the proprietary Samsung Health Sensor SDK .aar is present locally in android/wear/libs/."
    doLast {
        val found = samsungSensorSdkAars.files
        if (found.isEmpty()) {
            throw GradleException(
                "Missing Samsung Health Sensor SDK AAR in ${samsungSensorSdkDir.absolutePath}. " +
                    "Copy the official samsung-health-sensor-api-1.4.1.aar into android/wear/libs/ " +
                    "(excluded from Git via .gitignore)."
            )
        }
    }
}

android {
    namespace = "com.hai.aegis.wear"
    compileSdk = 36

    defaultConfig {
        // Matches phone app applicationId so Wear OS Data Layer API can pair phone <-> watch in S4-B.
        applicationId = "com.hai.aegis"
        minSdk = 30
        targetSdk = 36
        versionCode = 1
        versionName = "1.0.0-s4a"
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro",
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin {
    compilerOptions {
        jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17)
    }
}

tasks.named("preBuild") {
    dependsOn(verifySamsungSensorSdkPresent)
}

dependencies {
    implementation(samsungSensorSdkAars)
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.activity:activity-ktx:1.9.3")
    implementation("androidx.wear:wear:1.3.0")
    implementation("androidx.wear:wear-remote-interactions:1.1.0")
    implementation("androidx.concurrent:concurrent-futures-ktx:1.2.0")
    implementation("com.google.android.gms:play-services-wearable:19.0.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-play-services:1.8.1")

    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
