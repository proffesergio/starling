package com.starling.agent

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.starling.agent.data.TokenStore
import com.starling.agent.net.ExchangeRequest
import com.starling.agent.net.Interaction
import com.starling.agent.net.LoginRequest
import com.starling.agent.net.ReplyRequest
import com.starling.agent.net.SocialProfile
import com.starling.agent.net.StarlingApi
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch

data class UiState(
    val authed: Boolean = false,
    val loading: Boolean = false,
    val error: String? = null,
    val notice: String? = null,
    val profiles: List<SocialProfile> = emptyList(),
    val inbox: List<Interaction> = emptyList(),
)

class AgentViewModel(
    private val api: StarlingApi,
    private val tokenStore: TokenStore,
) : ViewModel() {

    private val _state = MutableStateFlow(UiState(authed = tokenStore.currentToken() != null))
    val state: StateFlow<UiState> = _state.asStateFlow()

    fun login(tenant: String, email: String, password: String) = viewModelScope.launch {
        _state.value = _state.value.copy(loading = true, error = null)
        runCatching { api.login(LoginRequest(tenant, email, password)) }
            .onSuccess {
                tokenStore.save(it.accessToken)
                _state.value = _state.value.copy(authed = true, loading = false)
                refresh()
            }
            .onFailure {
                _state.value = _state.value.copy(loading = false, error = "Login failed")
            }
    }

    /** Forwards a Facebook auth code to the server, which attaches the pages. */
    fun exchangeCode(code: String) = viewModelScope.launch {
        _state.value = _state.value.copy(loading = true, error = null)
        runCatching { api.exchangeMetaCode(ExchangeRequest(code = code)) }
            .onSuccess {
                _state.value = _state.value.copy(
                    loading = false,
                    notice = "${it.attached} page(s) connected",
                )
                refresh()
            }
            .onFailure {
                _state.value = _state.value.copy(loading = false, error = "Connect failed")
            }
    }

    fun refresh() = viewModelScope.launch {
        runCatching {
            val profiles = api.profiles()
            val inbox = api.inbox()
            profiles to inbox
        }.onSuccess { (profiles, inbox) ->
            _state.value = _state.value.copy(profiles = profiles, inbox = inbox, error = null)
        }.onFailure {
            _state.value = _state.value.copy(error = "Could not load")
        }
    }

    fun reply(interactionId: String, text: String) = viewModelScope.launch {
        runCatching { api.reply(interactionId, ReplyRequest(text)) }
            .onSuccess {
                _state.value = _state.value.copy(notice = "Replied")
                refresh()
            }
            .onFailure {
                _state.value = _state.value.copy(error = "Reply failed")
            }
    }

    fun logout() = viewModelScope.launch {
        tokenStore.clear()
        _state.value = UiState(authed = false)
    }

    fun clearBanners() {
        _state.value = _state.value.copy(error = null, notice = null)
    }
}
