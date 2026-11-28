// The trace reader refuses what `playGame` would never write.

import Testing
@testable import mj
@testable import Riichi

@Suite struct TraceTests {
    @Test func aWrittenTraceReadsBack() throws {
        let t = try parseTrace("mj-trace 1\nrules tenhou\nseed 7\nbots a,b,c,d\nlength east\n0 discard:1m\n")
        #expect(t.seed == 7 && t.bots == "a,b,c,d" && t.rules.length == .east && t.decisions.count == 1)
    }

    @Test func malformedTracesAreRefused() {
        let bad = [
            "",                                                  // nothing
            "rules tenhou\nseed 7\n",                            // no version line
            "mj-trace 2\nrules tenhou\nseed 7\n",                // unknown version
            "mj-trace 1\nrules typo\nseed 7\n",                  // unknown ruleset
            "mj-trace 1\nrules tenhou\nseed x\n",                // seed not a number
            "mj-trace 1\nrules tenhou\nrules tenhou\nseed 7\n",  // header twice
            "mj-trace 1\nrules tenhou\nseed 7\n0 discard:1m\nlength east\n",  // header after decisions
            "mj-trace 1\nseed 7\n",                              // no rules
        ]
        for text in bad {
            #expect(throws: DriverError.self, "\(text.debugDescription)") { _ = try parseTrace(text) }
        }
    }
}
