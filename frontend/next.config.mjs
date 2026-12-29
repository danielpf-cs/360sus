const config = {
  async rewrites() {
    return [{ source: "/api/backend/:path*", destination: `${process.env.SUS360_BACKEND_URL ?? "http://127.0.0.1:8000"}/:path*` }];
  },
};

export default config;
