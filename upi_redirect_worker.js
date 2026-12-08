// Cloudflare Worker: https://pay.yourdomain.com/pay?pa=...&pn=...&am=...&tn=...
// Telegram buttons only accept http/https links, so this page opens the UPI app.
export default {
  fetch(request) {
    const url = new URL(request.url);
    const params = new URLSearchParams(url.search);
    params.set("cu", "INR");
    const upi = "upi://pay?" + params.toString();

    const html = `<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pay via UPI</title></head>
<body style="font-family:sans-serif;text-align:center;padding:48px 20px">
<h3>Opening your UPI app…</h3>
<p><a href="${upi}" style="font-size:18px">Tap here if it doesn't open</a></p>
<script>location.href = ${JSON.stringify(upi)};</script>
</body></html>`;

    return new Response(html, {
      headers: { "content-type": "text/html;charset=utf-8" },
    });
  },
};
