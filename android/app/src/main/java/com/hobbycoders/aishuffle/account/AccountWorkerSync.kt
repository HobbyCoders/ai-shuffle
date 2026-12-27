package com.hobbycoders.aishuffle.account

import com.hobbycoders.aishuffle.model.Server
import kotlinx.coroutines.CancellationException
import java.io.IOException

internal class AccountWorkerSyncFailure(count: Int, val retryable: Boolean, val refused: Boolean = false) : IOException(
    "$count worker connection${if (count == 1) " needs" else "s need"} authorization. Your workers are still listed. Tap a worker or Refresh to retry." +
        if (refused) " $SIGN_IN_AGAIN" else "") {
    companion object {
        /** Shown when a worker answers 409 to a sign-in. */
        const val SIGN_IN_AGAIN = "If that does not help, sign out of your account in this app and sign in again. The worker then asks its owner once. Allow it only if both show the same code."
    }
}

/** One unavailable worker must not hide it or prevent another worker from loading. */
internal object AccountWorkerSync {
    suspend fun authorizePending(
        listed: List<Server>,
        accountMatches: () -> Boolean,
        save: (Server) -> Unit,
        enroll: suspend (Server) -> Server,
    ) {
        var failed = 0
        var retryable = true
        var refused = false
        for (worker in listed.filter { it.needsAccountAuthorization }) {
            check(accountMatches()) { "Account changed. Sign in again." }
            try {
                val authorized = enroll(worker)
                check(accountMatches()) { "Account changed. Sign in again." }
                save(authorized)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                // Only a hub/session rejection logs the account out. Worker
                // rejections are wrapped by WorkerEnrollment and stay local.
                if (e is HubFailure && e.status == 401) throw e
                check(accountMatches()) { "Account changed. Sign in again." }
                failed++
                retryable = retryable && WorkerEnrollment.retryable(e)
                refused = refused || (e is WorkerEnrollmentFailure && e.status == 409)
            }
        }
        if (failed > 0) throw AccountWorkerSyncFailure(failed, retryable, refused)
    }
}
