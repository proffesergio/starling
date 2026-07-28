package com.starling.agent.net

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import retrofit2.http.Body
import retrofit2.http.GET
import retrofit2.http.POST
import retrofit2.http.Path
import retrofit2.http.Query

// --- request/response DTOs ---------------------------------------------------

@Serializable
data class LoginRequest(
    @SerialName("tenant_slug") val tenantSlug: String,
    val email: String,
    val password: String,
)

@Serializable
data class LoginResponse(
    @SerialName("access_token") val accessToken: String,
    @SerialName("expires_in") val expiresIn: Int,
)

@Serializable
data class ExchangeRequest(
    val code: String,
    @SerialName("redirect_uri") val redirectUri: String? = null,
)

@Serializable
data class AttachedProfile(
    @SerialName("profile_id") val profileId: String,
    @SerialName("profile_name") val profileName: String,
    @SerialName("external_id") val externalId: String,
    @SerialName("granted_scopes") val grantedScopes: List<String>,
)

@Serializable
data class ExchangeResponse(
    val attached: Int,
    val profiles: List<AttachedProfile>,
)

@Serializable
data class SocialProfile(
    @SerialName("profile_id") val profileId: String,
    @SerialName("profile_name") val profileName: String,
    val platform: String,
    val status: String,
    @SerialName("days_until_expiry") val daysUntilExpiry: Int? = null,
    val unreplied: Int,
)

@Serializable
data class Interaction(
    @SerialName("interaction_id") val interactionId: String,
    @SerialName("profile_name") val profileName: String,
    @SerialName("author_name") val authorName: String,
    @SerialName("message_content") val messageContent: String,
    @SerialName("received_at") val receivedAt: String,
)

@Serializable
data class ReplyRequest(@SerialName("reply_text") val replyText: String)

@Serializable
data class ReplyResponse(
    @SerialName("reply_external_id") val replyExternalId: String,
)

// --- retrofit interface ------------------------------------------------------

interface StarlingApi {
    @POST("api/v1/console/login")
    suspend fun login(@Body body: LoginRequest): LoginResponse

    @POST("api/v1/oauth/meta/exchange")
    suspend fun exchangeMetaCode(@Body body: ExchangeRequest): ExchangeResponse

    @GET("api/v1/social/profiles")
    suspend fun profiles(): List<SocialProfile>

    @GET("api/v1/social/inbox")
    suspend fun inbox(
        @Query("unreplied_only") unrepliedOnly: Boolean = true,
    ): List<Interaction>

    @POST("api/v1/social/inbox/{id}/reply")
    suspend fun reply(
        @Path("id") interactionId: String,
        @Body body: ReplyRequest,
    ): ReplyResponse
}
