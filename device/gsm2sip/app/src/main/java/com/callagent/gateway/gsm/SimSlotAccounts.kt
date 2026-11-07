package com.callagent.gateway.gsm

/** Strict read-only probe protocol: identities stay on the handset. */
internal object SimSlotAccounts {
    fun parse(text: String, now: Long): Map<Int,String> {
        require(text.length <= 256)
        val lines=text.trim().lines()
        require(lines.size in 2..3)
        val checked=Regex("SIM-SLOTS-1 ([0-9]{1,16})").matchEntire(lines[0])?.groupValues?.get(1)?.toLongOrNull()
            ?: error("Invalid SIM mapping")
        require(checked<=now && now-checked<=2000)
        val slots=linkedMapOf<Int,String>()
        for(line in lines.drop(1)) {
            val match=Regex("([12]):([0-9a-f]{64})").matchEntire(line) ?: error("Invalid SIM mapping")
            require(slots.put(match.groupValues[1].toInt(),match.groupValues[2])==null)
        }
        require(slots.values.toSet().size==slots.size)
        return slots
    }
}
