package com.starling.agent.net

import com.starling.agent.BuildConfig
import com.starling.agent.data.TokenStore
import kotlinx.serialization.json.Json
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import retrofit2.Retrofit
import retrofit2.converter.kotlinx.serialization.asConverterFactory

/**
 * Builds the API client. The operator token is attached by an interceptor that
 * reads the latest value from [TokenStore] on every request, so a re-login is
 * picked up without rebuilding the client.
 */
object ServiceLocator {
    private val json = Json { ignoreUnknownKeys = true }

    fun api(tokenStore: TokenStore): StarlingApi {
        val client = OkHttpClient.Builder()
            .addInterceptor { chain ->
                val token = tokenStore.currentToken()
                val request = if (token != null) {
                    chain.request().newBuilder()
                        .header("Authorization", "Bearer $token")
                        .build()
                } else {
                    chain.request()
                }
                chain.proceed(request)
            }
            .build()

        return Retrofit.Builder()
            .baseUrl(BuildConfig.SERVER_BASE_URL.trimEnd('/') + "/")
            .client(client)
            .addConverterFactory(json.asConverterFactory("application/json".toMediaType()))
            .build()
            .create(StarlingApi::class.java)
    }
}
