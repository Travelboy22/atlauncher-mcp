import com.atlauncher.Gsons;
import com.atlauncher.data.DisableableMod;
import com.atlauncher.data.Instance;

import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;

/** Loads instance.json files with ATLauncher's own Gson setup and model classes, the same way InstanceManager does. */
public class ValidateInstance {
    public static void main(String[] args) throws Exception {
        int bad = 0;
        for (String a : args) {
            Path p = Paths.get(a).resolve("instance.json");
            try (InputStreamReader r = new InputStreamReader(Files.newInputStream(p), StandardCharsets.UTF_8)) {
                Instance i = Gsons.DEFAULT.fromJson(r, Instance.class);
                if (i == null || i.launcher == null) throw new IllegalStateException("no launcher section");
                StringBuilder sb = new StringBuilder();
                sb.append("OK ").append(a).append(" | name=").append(i.launcher.name).append(" mc=").append(i.id)
                  .append(" loader=").append(i.launcher.loaderVersion == null ? "none" : i.launcher.loaderVersion.type + " " + i.launcher.loaderVersion.version)
                  .append(" mods=").append(i.launcher.mods.size()).append(" libraries=").append(i.libraries.size())
                  .append(" mainClass=").append(i.mainClass);
                for (DisableableMod m : i.launcher.mods) {
                    if (m.type == null || m.file == null || m.name == null) throw new IllegalStateException("bad mod entry " + m.file);
                    if (m.modrinthProject != null && (m.modrinthProject.id == null || m.modrinthVersion == null || m.modrinthVersion.files == null))
                        throw new IllegalStateException("incomplete Modrinth data on " + m.file);
                }
                if (!i.launcher.mods.isEmpty()) {
                    DisableableMod m = i.launcher.mods.get(0);
                    sb.append(" | first mod: ").append(m.name).append(" type=").append(m.type)
                      .append(" modrinth=").append(m.modrinthProject == null ? "-" : m.modrinthProject.slug + "@" + m.modrinthVersion.versionNumber);
                }
                System.out.println(sb);
            } catch (Exception e) {
                bad++;
                System.out.println("FAIL " + a + " : " + e);
            }
        }
        System.exit(bad == 0 ? 0 : 1);
    }
}
