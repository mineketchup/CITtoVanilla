# CITtoVanilla
Vibecoded Python scripts to convert Minecraft CIT exclusive texture packs to a Vanilla one for 26.3.

It should support any CIT packs, even the old ones from 1.16







## Requirements
- Python
- Pillow _(optional)_
> install it by `pip install pillow` or using your package manager like `pacman -S python-pillow` for Arch
> 
> needed when CIT packs have files with .png extension but are internally JPEG which Vanilla is not compatible
- Minecraft 26.3 client jar _(optional)_
> go to your directory where Minecraft is installed and use that one, for example `/home/<user>/.local/share/PrismLauncher/libraries/com/mojang/minecraft/26.3/` for Prism Launcher on Linux







## Tested packs:

- Erstwhile v1.0 ([Planet Minecraft](https://www.planetminecraft.com/texture-pack/erstwhile-cit/))
- Ferncraft v1.0 ([Planet Minecraft](https://www.planetminecraft.com/texture-pack/ferncraft-v1-0/))
- Hananacraft v1.3 ([Planet Minecraft](https://www.planetminecraft.com/texture-pack/hananacraft-v1-0/))
- Heritage v1.2 ([Planet Minecraft](https://www.planetminecraft.com/texture-pack/heritage-cit/))
- Kaydicraft v1.45 ([Modrinth](https://modrinth.com/resourcepack/kaydicraft-cit))
- Marcraft v1.0 ([Planet Minecraft](https://www.planetminecraft.com/texture-pack/marcraft-cit-v1-0-5699924/))
- Mizunos 16 Craft JE v1.1_170726 ([official site](https://mizunomcmemo.blogspot.com/p/cit.html))
- Moondrop v1.0.2 ([Planet Minecraft](https://www.planetminecraft.com/texture-pack/moondrop-cit-v-1/))







## Usage



### cit-to-vanilla-converter.py
```
python cit-to-vanilla-converter.py "Cit Pack.zip" -o "Output Folder"
```
`Cit Pack.zip` is the original CIT resource pack

with `-o` you specify the output folder




#### Options
```
--namespace name
```
without this option it defaults the namespace to cit_to_vanilla. Very recommended to set a unique one if you want to [use multiple CIT packs](#pack-mergerpy)
```
--external-pack "External Pack.zip"
```
some CIT packs depend on other pack's textures, in those cases you need to specify the pack which  depends on (example case is Erstwhile depending on two textures of Mizunos)
```
--client-jar path/to/minecraft-26.3-client.jar
```
without this option when renaming an item in an anvil it will use the name of the file. if client jar is provided with this option, item names will try to use the Vanilla name as a base (example: acacia_fence_0 will become Acacia Fence_0)
```
--language en_us
```
to be used together with the client jar option, you can specify the language for the Vanilla name (example: if French is specified acacia_fence_0 will be Barrière en Acacia_0)

- Example with all the options
```
python cit-to-vanilla-converter.py "Erstwhile_CIT_v1.0.zip" -o "Erstwhile Folder" --client-jar minecraft-26.3-client.jar --language en_us --namespace erstwhile --external-pack "Mizunos 16 Craft JE CIT_1.21.1-1.1_170726.zip" 
```


---

### pack-merger.py
If you try to use the converted packs together you will see that some renamed items disappear. This is a limitation since every pack specifies the renamed state of an item making it impossible to coexist when they specify the same item. For this reason you have to use this second script to merge the converted packs together. Specify a [unique namespace](#options) to use this sript!
```
python pack-merger.py "CIT pack 1.zip" "CIT pack 2.zip" "CIT pack 3.zip" -o "Merged Pack.zip" --name "Merged Pack"
```
`--name` is to specify the description of the pack in pack.meta

#### Options
```
--pack-icon icon.png
```
you can provide your icon image for the pack, otherwise it will default to the first pack in the row

- Example with all the options
```
python pack-merger.py "Mizunos 16 Craft JE CIT_1.21.1-1.1_170726_Vanilla_26.3_RP.zip" "Erstwhile_CIT_v1.0_Vanilla_26.3_RP.zip" "ferncraft-v1-0_Vanilla_26.3_RP.zip" -o "Combined_VanillaConvCIT.zip" --name "Mizunos + Erstwhile + Ferncraft converted to Vanilla and merged" --pack-icon "my-icon.png"
```
