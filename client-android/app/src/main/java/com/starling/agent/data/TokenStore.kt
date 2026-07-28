package com.starling.agent.data

import android.content.Context
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import androidx.datastore.preferences.preferencesDataStore
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking

private val Context.dataStore by preferencesDataStore(name = "starling")

/**
 * Persists the operator bearer token. Read synchronously by the OkHttp
 * interceptor (which runs off the main thread), written asynchronously on
 * login and logout.
 */
class TokenStore(private val context: Context) {
    private val key = stringPreferencesKey("operator_token")

    fun currentToken(): String? = runBlocking {
        context.dataStore.data.first()[key]
    }

    suspend fun save(token: String) {
        context.dataStore.edit { it[key] = token }
    }

    suspend fun clear() {
        context.dataStore.edit { it.remove(key) }
    }
}
