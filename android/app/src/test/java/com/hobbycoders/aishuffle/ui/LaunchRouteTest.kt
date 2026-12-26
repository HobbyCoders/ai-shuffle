package com.hobbycoders.aishuffle.ui

import com.hobbycoders.aishuffle.model.Server
import org.junit.Assert.assertEquals
import org.junit.Test

/** Where a tap on the icon goes, before anything is on screen. */
class LaunchRouteTest {
    private val studio = Server("studio", "Studio", "https://studio.example", "aim_studio", "phone")
    private val laptop = Server("laptop", "Laptop", "https://laptop.example", "aim_laptop", "phone")
    private val listed = laptop.copy(id = "listed", apiKey = "", accountId = "account", hubUrl = "https://hub.example", hubServerId = "listed")

    @Test fun nothingSavedShowsWelcomeOrHowToLinkTheFirstWorker() {
        assertEquals(LaunchRoute.Welcome, LaunchRoute.decide(signedIn = false, workers = emptyList()))
        assertEquals(LaunchRoute.FirstWorker, LaunchRoute.decide(signedIn = true, workers = emptyList()))
    }

    @Test fun theLastUsedWorkerOpensAtOnceSignedInOrNot() {
        for (signedIn in listOf(true, false))
            assertEquals(LaunchRoute.Chat(laptop), LaunchRoute.decide(signedIn, listOf(laptop, studio)))
    }

    @Test fun anAddressTheAppMayNotUseNeverTrapsTheLaunch() {
        for (url in listOf("http://laptop.example", "not a URL", "https://laptop.example/path")) {
            val old = laptop.copy(baseUrl = url)
            assertEquals(url, LaunchRoute.Chat(studio), LaunchRoute.decide(signedIn = false, workers = listOf(old, studio)))
            assertEquals(url, LaunchRoute.Choose, LaunchRoute.decide(signedIn = false, workers = listOf(old)))
        }
    }

    @Test fun aWorkerWithoutAKeyIsSkippedAndNeverOpenedByItself() {
        assertEquals(LaunchRoute.Chat(studio), LaunchRoute.decide(signedIn = true, workers = listOf(listed, studio)))
        assertEquals(LaunchRoute.Choose, LaunchRoute.decide(signedIn = true, workers = listOf(listed)))
    }
}
