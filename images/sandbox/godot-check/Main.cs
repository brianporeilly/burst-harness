using Godot;

// The image's check: C# compiled against the bundled packages, loaded by Godot, and run.
public partial class Main : Node
{
    public override void _Ready()
    {
        GD.Print("csharp ran");
        GetTree().Quit();
    }
}
