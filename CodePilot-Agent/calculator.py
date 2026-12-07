def add(a, b):
    """Returns the sum of a and b."""
    return a + b

def subtract(a, b):
    """Returns the difference between a and b."""
    return a - b

def multiply(a, b):
    """Returns the product of a and b."""
    return a * b

def divide(a, b):
    """Returns the quotient of a and b. Handles division by zero."""
    if b == 0:
        raise ValueError("Cannot divide by zero.")
    return a / b

def main():
    print("=== Calculator Sample Outputs ===")
    a, b = 10, 5
    print(f"add({a}, {b}) = {add(a, b)}")
    print(f"subtract({a}, {b}) = {subtract(a, b)}")
    print(f"multiply({a}, {b}) = {multiply(a, b)}")
    print(f"divide({a}, {b}) = {divide(a, b)}")

    print("\nTesting Division by Zero:")
    try:
        divide(10, 0)
    except ValueError as e:
        print(f"Caught expected error: {e}")

if __name__ == "__main__":
    main()
