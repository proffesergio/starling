# kotlinx.serialization keeps generated serializers via annotations.
-keepattributes *Annotation*, InnerClasses
-dontnote kotlinx.serialization.**
-keepclassmembers class com.starling.agent.net.** {
    *** Companion;
}
-keepclasseswithmembers class com.starling.agent.net.** {
    kotlinx.serialization.KSerializer serializer(...);
}

# Facebook SDK
-keep class com.facebook.** { *; }
