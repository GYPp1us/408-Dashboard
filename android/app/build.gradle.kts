import java.util.Properties

plugins {
    id("com.android.application")
}

val localSigningProperties = Properties().apply {
    val propertiesFile = rootProject.file("../.signing/release.properties")
    if (propertiesFile.exists()) propertiesFile.inputStream().use(::load)
}
fun signingValue(environmentName: String, propertyName: String): String? =
    providers.environmentVariable(environmentName).orNull ?: localSigningProperties.getProperty(propertyName)

val releaseStoreFilePath = signingValue("MUTSUMI_FOCUS_STORE_FILE", "storeFile")
val releaseStorePassword = signingValue("MUTSUMI_FOCUS_STORE_PASSWORD", "storePassword")
val releaseKeyAlias = signingValue("MUTSUMI_FOCUS_KEY_ALIAS", "keyAlias")
val releaseKeyPassword = signingValue("MUTSUMI_FOCUS_KEY_PASSWORD", "keyPassword")
val releaseSigningReady = listOf(
    releaseStoreFilePath,
    releaseStorePassword,
    releaseKeyAlias,
    releaseKeyPassword,
).all { !it.isNullOrBlank() }
val dashboardUrl = providers.environmentVariable("MUTSUMI_FOCUS_URL").orNull
    ?: "https://platform.arcol.site/"
val vivoAtomicScene = providers.environmentVariable("MUTSUMI_VIVO_ATOMIC_SCENE").orNull
    ?: "FOCUS_TIMER"
val historicalIslandOnly = providers.environmentVariable("MUTSUMI_VIVO_ISLAND_ONLY").orNull == "1"

android {
    namespace = "com.mutsumi.focus"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.mutsumi.focus"
        minSdk = 26
        targetSdk = 36
        versionCode = 39
        versionName = "1.0.0-rc3hotfix1"
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
        buildConfigField("String", "DASHBOARD_URL", "\"$dashboardUrl\"")
        buildConfigField("String", "VIVO_ATOMIC_SCENE", "\"$vivoAtomicScene\"")
        buildConfigField("boolean", "VIVO_HISTORICAL_ISLAND_ONLY", historicalIslandOnly.toString())
    }

    signingConfigs {
        create("release") {
            if (releaseSigningReady) {
                storeFile = file(requireNotNull(releaseStoreFilePath))
                storePassword = releaseStorePassword
                keyAlias = releaseKeyAlias
                keyPassword = releaseKeyPassword
            }
        }
    }

    buildTypes {
        debug {
            applicationIdSuffix = ".debug"
            versionNameSuffix = "-debug"
        }
        release {
            isMinifyEnabled = false
            if (releaseSigningReady) signingConfig = signingConfigs.getByName("release")
        }
    }

    buildFeatures {
        buildConfig = true
    }

    // An emulator may trust a generated local CA in Debug only. The supplied
    // directory contains test resources, never production certificates/keys.
    providers.environmentVariable("MUTSUMI_FOCUS_TEST_RES").orNull?.let {
        sourceSets.getByName("debug").res.srcDir(it)
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    testOptions {
        unitTests.isReturnDefaultValues = true
    }
}

tasks.register("checkReleaseSigning") {
    doLast {
        check(releaseSigningReady) {
            "Release signing requires MUTSUMI_FOCUS_STORE_FILE, MUTSUMI_FOCUS_STORE_PASSWORD, MUTSUMI_FOCUS_KEY_ALIAS and MUTSUMI_FOCUS_KEY_PASSWORD"
        }
        check(file(requireNotNull(releaseStoreFilePath)).exists()) {
            "Release keystore does not exist: $releaseStoreFilePath"
        }
    }
}

tasks.matching { it.name == "preReleaseBuild" }.configureEach {
    dependsOn("checkReleaseSigning")
}

dependencies {
    implementation("androidx.activity:activity:1.13.0")
    implementation("androidx.core:core-ktx:1.17.0")
    // 1.3.0 uses Kotlin 2.2 metadata, compatible with AGP's built-in compiler.
    implementation("com.flyfishxu:kadb:1.3.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-core:1.10.2")
    testImplementation("junit:junit:4.13.2")
    // Exercise persisted island schedules with actual JSON rather than Android JVM stubs.
    testImplementation("org.json:json:20240303")
}
