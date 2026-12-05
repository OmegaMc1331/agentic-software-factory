import { resolve } from "node:path";
import { rspack } from "@rspack/core";
import { ReactRefreshRspackPlugin } from "@rspack/plugin-react-refresh";

export async function watchDashboard(app, output, entries) {
  const client = resolve(app, "tooling/refresh-client.mjs");
  const compiler = rspack({
    context: app,
    mode: "development",
    devtool: "source-map",
    optimization: { emitOnErrors: false },
    entry: Object.fromEntries(
      Object.entries(entries).map(([name, path]) => [name, [client, "./" + path]])
    ),
    output: {
      path: output,
      filename: "assets/[name].js",
      chunkFilename: "assets/[name].js",
      assetModuleFilename: "assets/[name]-[contenthash][ext]",
      publicPath: "/",
    },
    resolve: { extensions: [".tsx", ".ts", ".jsx", "..."] },
    module: {
      rules: [
        {
          test: /\.[jt]sx?$/,
          include: resolve(app, "src"),
          use: {
            loader: "builtin:swc-loader",
            options: {
              detectSyntax: "auto",
              jsc: {
                transform: { react: { runtime: "automatic", development: true, refresh: true } },
              },
            },
          },
        },
        { test: /\.css$/, type: "css/auto" },
        { test: /\.(woff2?|png|svg)$/, type: "asset/resource" },
      ],
    },
    plugins: [new ReactRefreshRspackPlugin(), new rspack.HotModuleReplacementPlugin()],
  });
  const listeners = new Set();
  let latest;
  let assets;
  const send = (stream) => stream.write(`data: ${JSON.stringify(latest)}\n\n`);
  const watch = compiler.watch({}, (error, stats) => {
    if (error || stats.hasErrors()) {
      latest = { status: "failed" };
      console.error(error?.message ?? stats.toString({ all: false, errors: true }));
    } else {
      const { hash, entrypoints } = stats.toJson({ all: false, hash: true, entrypoints: true });
      assets = entrypoints;
      latest = { status: "ready", hash };
    }
    for (const listener of listeners) send(listener);
  });
  return {
    watchEvents(response) {
      response.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
      });
      response.write(": connected\n\n");
      listeners.add(response);
      if (latest) send(response);
      response.once("close", () => listeners.delete(response));
    },
    entryAssets(page) {
      return assets?.[page]?.assets
        .map(({ name }) => name)
        .filter((name) => /\.(js|css)$/.test(name));
    },
    async close() {
      for (const listener of listeners) listener.end();
      await new Promise((done, fail) => watch.close((error) => (error ? fail(error) : done())));
      await new Promise((done, fail) => compiler.close((error) => (error ? fail(error) : done())));
    },
  };
}
