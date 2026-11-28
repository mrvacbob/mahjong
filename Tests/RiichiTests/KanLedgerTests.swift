// The kan ledger's counts, and that a round steps the same with and without
// event listeners (ledger changes must not sit inside `emit`'s lazy argument).

import Testing
@testable import Riichi

@Suite struct KanLedgerTests {
    @Test func aClosedKanShowsItsIndicatorAtOnce() {
        var k = KanLedger()
        k.make()
        #expect(k.owed == 1)
        #expect(k.showIndicator() == 1)
        #expect(k.drawReplacement() == 0)
        #expect(k.made == 1 && k.replacements == 1 && k.indicators == 1 && k.owed == 0)
    }

    @Test func anOpenKanAfterAnOpenKanOwesTwoForAMoment() {
        var k = KanLedger()
        k.make()
        #expect(k.drawReplacement() == 0)
        k.make()                     // the first indicator is still due
        #expect(k.owed == 2)
        #expect(k.showIndicator() == 1)
        #expect(k.drawReplacement() == 1)
        #expect(k.owed == 1)
        #expect(k.showIndicator() == 2)
        #expect(k.owed == 0)
    }

    /// Whole games stepped twice, with and without an event buffer, reach the same
    /// kan counts and scores.
    @Test func listenersDoNotChangeTheLedger() throws {
        for seed in UInt64(0)..<40 {
            var events: [Event] = []
            var loud = try GameState(rules: .tenhou, seed: seed, events: &events)
            var quiet = try GameState(rules: .tenhou, seed: seed)
            var steps = 0
            while !loud.isOver && steps < 20_000 {
                steps += 1
                // Take every kan on offer, else the first legal action.
                func pick(_ acts: [Action]) -> Action {
                    acts.first { if case .ankan = $0 { true } else if case .kakan = $0 { true } else { $0 == .daiminkan } } ?? acts[0]
                }
                if case .turn(let seat, _) = loud.phase {
                    let a = pick(loud.legalActions(for: seat))
                    try loud.apply(a, by: seat, events: &events)
                    try quiet.apply(a, by: seat)
                } else {
                    var answers = Answers()
                    for s in loud.seatsToAnswer { answers[s] = pick(loud.legalActions(for: s)) }
                    try loud.resolve(answers, events: &events)
                    try quiet.resolve(answers)
                }
                #expect(loud.round.kan == quiet.round.kan)
                #expect(loud.round.scores == quiet.round.scores)
                events.removeAll(keepingCapacity: true)
            }
            #expect(loud.isOver && quiet.isOver)
        }
    }
}
