import { describe, expect, it } from "vitest";
import { money, roundDecimal, shiftPoint, signOf } from "./format";
import { addStrings } from "./pages/StartFlow";

describe("decimal formatting without floats", () => {
  it("rounds half-up on the digits", () => {
    expect(roundDecimal("1.005", 2)).toBe("1.01");
    expect(roundDecimal("0.1", 2)).toBe("0.10");
    expect(roundDecimal("9.999", 2)).toBe("10.00");
    expect(roundDecimal("-0.004", 2)).toBe("0.00");
    expect(roundDecimal("1E-7", 3)).toBe("0.000");
  });
  it("formats money with sign and currency", () => {
    expect(money({ amount: "1234.5", currency: "USD" })).toBe("1,234.50 USD");
    expect(money({ amount: "12", currency: "USD" }, { signed: true })).toBe("+12.00 USD");
    expect(money({ amount: "-0.3", currency: "ZAR" })).toBe("-0.30 ZAR");
    expect(signOf({ amount: "-0.00", currency: "USD" })).toBe(0);
  });
  it("adds 10 + 100 = 110 exactly", () => {
    expect(addStrings("10.00", "100.00")).toBe("110.00");
    expect(addStrings("0.1", "0.2")).toBe("0.3");
    expect(shiftPoint("0.853", 2)).toBe("85.3");
  });
});
