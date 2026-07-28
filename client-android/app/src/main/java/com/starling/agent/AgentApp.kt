package com.starling.agent

import android.app.Application
import com.facebook.FacebookSdk

class AgentApp : Application() {
    override fun onCreate() {
        super.onCreate()
        // Reads ApplicationId and ClientToken from the manifest meta-data.
        // The client token is safe to ship; the app secret lives only on the
        // server and performs the code->token exchange.
        FacebookSdk.sdkInitialize(applicationContext)
    }
}
