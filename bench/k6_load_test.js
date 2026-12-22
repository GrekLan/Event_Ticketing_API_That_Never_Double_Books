import http from "k6/http";
import { check } from "k6";
import { Counter, Trend } from "k6/metrics";

// Configuration via environment variables (defaults match the PDF ship gate)
const API_URL = __ENV.API_URL || "http://localhost:8000";
const EVENT_ID = __ENV.EVENT_ID || "1";
const SEAT_POOL_SIZE = parseInt(__ENV.SEAT_POOL_SIZE || "50", 10);
const VUS = parseInt(__ENV.VUS || "1000", 10);
const DURATION = __ENV.DURATION || "30s";

// Everyone fights over the same front-row seats (IDs 1..SEAT_POOL_SIZE)
const SEATS = Array.from({ length: SEAT_POOL_SIZE }, (_, idx) => idx + 1);

const holdLatency = new Trend("hold_latency_ms", true);
const checkoutLatency = new Trend("checkout_latency_ms", true);
const holdConflicts = new Counter("hold_conflicts_409");
const checkoutSuccess = new Counter("checkout_success_200");
const unexpectedErrors = new Counter("unexpected_errors");

export const options = {
  vus: VUS,
  duration: DURATION,
  thresholds: {
    // 409 conflicts are expected under contention; only 5xx / unexpected statuses count.
    unexpected_errors: ["count==0"],
  },
};

function uuidv4() {
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (ch) => {
    const r = (Math.random() * 16) | 0;
    const v = ch === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

const JSON_HEADERS = { "Content-Type": "application/json" };

export default function () {
  const seat = SEATS[Math.floor(Math.random() * SEATS.length)];

  const holdRes = http.post(
    `${API_URL}/events/${EVENT_ID}/holds`,
    JSON.stringify({ seats: [seat], buyerRef: `vu-${__VU}` }),
    { headers: JSON_HEADERS, responseCallback: http.expectedStatuses(201, 409) }
  );
  holdLatency.add(holdRes.timings.duration);

  if (holdRes.status === 409) {
    holdConflicts.add(1);
    return;
  }

  if (holdRes.status !== 201) {
    unexpectedErrors.add(1);
    return;
  }

  const orderId = holdRes.json("orderId");
  const key = uuidv4();

  const checkoutRes = http.post(
    `${API_URL}/orders/${orderId}/checkout`,
    JSON.stringify({ email: `vu-${__VU}@example.com` }),
    {
      headers: { ...JSON_HEADERS, "Idempotency-Key": key },
      responseCallback: http.expectedStatuses(200, 409),
    }
  );
  checkoutLatency.add(checkoutRes.timings.duration);

  check(checkoutRes, {
    "checkout returned 200 or expected 409": (r) => r.status === 200 || r.status === 409,
  });

  if (checkoutRes.status === 200) {
    checkoutSuccess.add(1);
  } else if (checkoutRes.status !== 409) {
    unexpectedErrors.add(1);
  }
}
