package com.hobbycoders.aishuffle.ui

import com.hobbycoders.aishuffle.model.Server

/**
 * What a worker's page is told another worker is called. A worker paired directly with this
 * phone is saved under its address, which is nobody else's business: the page gets the name
 * that worker gives itself, or a neutral one. The app's own screens go on showing the address.
 */
internal object WorkerNames {
    /** A container's id, or an install id: what a worker calls itself when nobody named it. */
    private val MACHINE_ID = Regex("[0-9a-f]{12}|[0-9a-f]{64}|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", RegexOption.IGNORE_CASE)
    private val HOST_NAME = Regex("[A-Za-z0-9_-]+(\\.[A-Za-z0-9_-]+)+\\.?(:\\d+)?")
    private const val MAX = 80

    /** [raw] as a name for the worker at [server], or null when it is an id or an address. */
    fun usable(raw: String?, server: Server): String? {
        val name = raw?.filterNot { it.isISOControl() }?.trim()?.take(MAX)
        if (name.isNullOrEmpty() || MACHINE_ID.matches(name) || "://" in name || name.count { it == ':' } > 1) return null
        val host = server.host.replace(Regex(":\\d+$"), "")
        if (name.contains(host, ignoreCase = true)) return null
        // A host name with its domain is an address too; its first part is the machine's name.
        return if (HOST_NAME.matches(name)) name.substringBefore('.').takeIf { part -> part.any { it.isLetter() } && !MACHINE_ID.matches(part) } else name
    }

    /** By id, for the page of [current]. Two that would read the same get the same few letters of their id each time. */
    fun forPage(workers: List<Server>, current: String, own: (String) -> String?): Map<String, String> {
        val names = workers.associate { worker ->
            worker.id to when {
                worker.accountId != null -> worker.name.takeUnless { MACHINE_ID.matches(it.trim()) } ?: unnamed(worker)
                // This page is at that address.
                worker.id == current -> usable(own(worker.id), worker) ?: worker.name
                else -> usable(worker.name, worker) ?: usable(own(worker.id), worker) ?: unnamed(worker)
            }
        }
        val same = names.values.groupingBy { it.lowercase() }.eachCount()
        return names.mapValues { (id, name) ->
            if (same.getValue(name.lowercase()) == 1) name else "$name (${id.substringAfterLast(':').take(8)})"
        }
    }

    private fun unnamed(worker: Server) = "Worker ${worker.id.substringAfterLast(':').take(4)}"
}
