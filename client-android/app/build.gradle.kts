plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.serialization")
}

android {
    namespace = "com.starling.agent"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.starling.agent"
        minSdk = 24
        targetSdk = 35
        versionCode = 1
        versionName = "1.0.0"

        // Server base URL and Facebook app id come from local.properties or CI
        // secrets, never hard-coded. The Facebook *client token* is public by
        // design; the app secret is NEVER shipped here.
        buildConfigField(
            "String",
            "SERVER_BASE_URL",
            "\"${project.findProperty("SERVER_BASE_URL") ?: "http://10.0.2.2:8080"}\"",
        )
        resValue("string", "facebook_app_id", "${project.findProperty("FACEBOOK_APP_ID") ?: ""}")
        resValue("string", "facebook_client_token", "${project.findProperty("FACEBOOK_CLIENT_TOKEN") ?: ""}")
        resValue("string", "fb_login_protocol_scheme", "fb${project.findProperty("FACEBOOK_APP_ID") ?: ""}")
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
    buildFeatures {
        compose = true
        buildConfig = true
    }
    composeOptions { kotlinCompilerExtensionVersion = "1.5.15" }
}

dependencies {
    val composeBom = platform("androidx.compose:compose-bom:2024.12.01")
    implementation(composeBom)
    androidTestImplementation(composeBom)

    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.activity:activity-compose:1.9.3")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.ui:ui-tooling-preview")
    implementation("androidx.lifecycle:lifecycle-viewmodel-compose:2.8.7")
    implementation("androidx.datastore:datastore-preferences:1.1.1")

    // Networking
    implementation("com.squareup.retrofit2:retrofit:2.11.0")
    implementation("com.squareup.retrofit2:converter-kotlinx-serialization:2.11.0")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.7.3")

    // Facebook Login — used purely as an OAuth identity provider. It prefers
    // native SSO through the installed Facebook app and falls back to a Chrome
    // Custom Tab. No package querying, no QUERY_ALL_PACKAGES.
    implementation("com.facebook.android:facebook-login:17.0.2")

    debugImplementation("androidx.compose.ui:ui-tooling")
}
