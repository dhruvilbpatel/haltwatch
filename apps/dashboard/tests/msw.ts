import { setupServer } from "msw/node";

/** Each test adds its handlers with server.use(...); unmatched requests fail the test. */
export const server = setupServer();
