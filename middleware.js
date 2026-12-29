/**
 * Runs on Vercel's edge, in front of the API rewrites in vercel.json.
 *
 * It adds a secret only this site and the API know, so the API can tell a
 * visitor address Vercel reported from one a stranger wrote by calling the API
 * host directly. Without EDGE_SECRET in the Vercel project's settings it
 * changes nothing. A request header, so the browser never sees it.
 */
export const config = {
  matcher: ['/auth/:path*', '/projects/:path*', '/projects', '/jobs/:path*',
    '/gallery/:path*', '/gallery', '/admin/:path*', '/stats/:path*', '/stats', '/health'],
};

export default function middleware(request) {
  const secret = process.env.EDGE_SECRET;
  const headers = new Headers(request.headers);
  // Whatever the visitor sent under this name is never passed on.
  headers.delete('x-srezix-edge');
  if (secret) headers.set('x-srezix-edge', secret);

  // What `next({ request: { headers } })` from @vercel/functions returns.
  const out = new Headers({ 'x-middleware-next': '1' });
  const names = [];
  headers.forEach((value, name) => {
    names.push(name);
    out.set(`x-middleware-request-${name}`, value);
  });
  out.set('x-middleware-override-headers', names.join(','));
  return new Response(null, { headers: out });
}
